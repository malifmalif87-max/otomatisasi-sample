#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <PubSubClient.h>
#include <SPI.h>
#include <Adafruit_GFX.h>
#include <Adafruit_ST7789.h>
#include <Preferences.h>
#include <time.h>

// ================= KONFIGURASI WIFI & HIVEMQ =================
const char* ssid          = "AndroidAPB6F1";
const char* password      = "azov5127";

const char* mqtt_server   = "311c949a8e4d44afb405b9efa6f0a4e4.s1.eu.hivemq.cloud";
const int   mqtt_port     = 8883;
const char* mqtt_user     = "otomatisasi_sampling";
const char* mqtt_password = "sampling123";
const char* mqtt_topic    = "otomatisasi_sampling/qc/sampling";
const char* mqtt_cmd_topic= "otomatisasi_sampling/qc/cmd";

// ================= KONFIGURASI WAKTU (WIB / UTC+7) =================
const char* ntpServer          = "pool.ntp.org";
const long  gmtOffset_sec      = 7 * 3600; // WIB = UTC+7 (25200 detik)
const int   daylightOffset_sec = 0;

// ================= PIN HARDWARE =================
#define TFT_CS          15
#define TFT_DC          21
#define TFT_RST          4
#define PIN_PROX_TURUN  26  // Output optocoupler sensor proximity (active LOW)
#define PIN_TRIG_MESIN  27  // Sinyal trigger dari mesin via optocoupler (active LOW)
#define PIN_BTN_MUTE    25  // Tombol tunggal: tekan singkat = mute buzzer, tekan lama = reset counter (active LOW)
#define PIN_RELAY_ALARM 32  // Output ke Relay Lampu Rotator + Buzzer 24V DC

// Logika Relay (kebanyakan modul relay adalah Active LOW)
// Tukar menjadi HIGH dan LOW jika modul relay Anda bertipe Active HIGH
#define RELAY_ON        LOW
#define RELAY_OFF       HIGH

// ================= WARNA RGB565 (ST7789) =================
#define WARNA_HITAM   0x0000
#define WARNA_PUTIH   0xFFFF
#define WARNA_HIJAU   0x07E0
#define WARNA_MERAH   0xF800
#define WARNA_BIRU    0x001F
#define WARNA_KUNING  0xFFE0
#define WARNA_ABU     0x7BEF
#define WARNA_CYAN    0x07FF

Adafruit_ST7789 tft = Adafruit_ST7789(TFT_CS, TFT_DC, TFT_RST);

int counterBerhasil = 0;
int counterGagal = 0;
int gagalBeruntun = 0;
const int BATAS_GAGAL_ALARM = 2; // Alarm nyala jika gagal >= 2 kali beruntun
String statusSaatIni = "STANDBY";

// State Shift (SHIFT 1 / SHIFT 2 / SHIFT 3)
String shiftAktif = "SHIFT 1";
String shiftTerakhir = "";
bool waktuTersinkron = false;

// State jendela validasi (Trigger Mesin + Timeout)
bool windowAktif = false;
bool prevTriggerState = HIGH;
unsigned long windowStartTime = 0;
unsigned long resetMessageUntil = 0;

// State tombol tunggal di GPIO 25 (Short Press = Mute, Long Press = Reset)
bool btnMuteSedangDitekan = false;
bool btnMuteLongTriggered = false;
unsigned long btnMutePressStart = 0;
unsigned long lastBtnMuteChangeTime = 0;

// Timer Non-Blocking (millis)
unsigned long lastWifiReconnectAttempt = 0;
unsigned long lastMqttReconnectAttempt = 0;
unsigned long lastHeartbeatTime = 0;
unsigned long lastShiftCheckTime = 0;
unsigned long lastSensorDebounceTime = 0;
unsigned long lastTriggerDebounceTime = 0;

const unsigned long WIFI_CONNECT_TIMEOUT_MS = 10000; // Batas tunggu WiFi saat boot (10 detik), lalu tetap jalan mode lokal
const unsigned long WIFI_RECONNECT_INTERVAL = 10000; // Coba reconnect WiFi di background tiap 10 detik
const unsigned long MQTT_RECONNECT_INTERVAL = 3000;
const unsigned long HEARTBEAT_INTERVAL      = 4000;
const unsigned long SHIFT_CHECK_INTERVAL    = 2000;
const unsigned long VALIDATION_WINDOW_MS    = 3000;
const unsigned long SENSOR_DEBOUNCE_MS      = 150;
const unsigned long TRIGGER_DEBOUNCE_MS     = 150;
const unsigned long BUTTON_DEBOUNCE_MS      = 60;
const unsigned long LONG_PRESS_RESET_MS     = 1500; // Durasi tekan lama (1.5 detik) untuk reset penuh

WiFiClientSecure espClient;
PubSubClient client(espClient);
Preferences prefs;
int statusKoneksiTerakhir = -1; // -1=init, 0=WiFi putus (Merah), 1=WiFi OK/MQTT putus (Kuning), 2=Online penuh (Hijau)
bool perluSinkronOffline = false; // Menandai ada data counter yang terjadi saat WiFi/MQTT putus

// Deklarasi fungsi yang dipanggil di callback
void setAlarm(bool aktif);
void perbaruiAngkaLCD();
void perbaruiStatusBawah(String pesan, uint16_t warna);
void tampilkanStatusStandby();
void perbaruiIndikatorKoneksiLCD(bool paksa = false);
void kirimEventSiklus(String statusTeks, unsigned long durasiMs = 0);
void kirimStatusValidasiMulai();
void simpanCounterNVS();

// ================= PENYIMPANAN COUNTER KE MEMORI INTERNAL ESP32 (NVS) =================
void simpanCounterNVS() {
  prefs.begin("qc_counter", false);
  prefs.putInt("berhasil", counterBerhasil);
  prefs.putInt("gagal", counterGagal);
  prefs.putInt("beruntun", gagalBeruntun);
  prefs.putString("shift", shiftAktif);
  prefs.putBool("pending", perluSinkronOffline);
  prefs.end();
}

void muatCounterNVS() {
  prefs.begin("qc_counter", true);
  int savedBerhasil = prefs.getInt("berhasil", 0);
  int savedGagal = prefs.getInt("gagal", 0);
  int savedBeruntun = prefs.getInt("beruntun", 0);
  String savedShift = prefs.getString("shift", "");
  bool savedPending = prefs.getBool("pending", false);
  prefs.end();

  // Jika ESP32 menyala kembali di shift yang berbeda setelah mati lampu, mulai dari 0 untuk shift baru
  if (waktuTersinkron && savedShift.length() > 0 && savedShift != shiftAktif) {
    counterBerhasil = 0;
    counterGagal = 0;
    gagalBeruntun = 0;
    perluSinkronOffline = false;
    simpanCounterNVS();
    Serial.println("[NVS] Shift berubah selama mati lampu -> Counter dimulai dari 0 untuk " + shiftAktif);
  } else {
    counterBerhasil = savedBerhasil;
    counterGagal = savedGagal;
    gagalBeruntun = savedBeruntun;
    perluSinkronOffline = savedPending;
    if (!waktuTersinkron && savedShift.length() > 0) {
      shiftAktif = savedShift;
    }
    Serial.printf("[NVS] Data dipulihkan: Berhasil=%d, Gagal=%d, Beruntun=%d, Shift=%s, PendingSync=%d\n",
                  counterBerhasil, counterGagal, gagalBeruntun, shiftAktif.c_str(), perluSinkronOffline ? 1 : 0);
  }
}

// ================= PENENTUAN SHIFT BERDASARKAN JAM WIB =================
String deteksiShiftWIB(int jam) {
  if (jam >= 7 && jam < 15) {
    return "SHIFT 1";
  } else if (jam >= 15 && jam < 23) {
    return "SHIFT 2";
  } else {
    return "SHIFT 3";
  }
}

void sinkronkanWaktuNTP() {
  if (WiFi.status() != WL_CONNECTED) return;

  configTime(gmtOffset_sec, daylightOffset_sec, ntpServer);
  struct tm timeinfo;
  unsigned long startAttempt = millis();
  while (!getLocalTime(&timeinfo) && (millis() - startAttempt < 5000)) {
    delay(200);
  }

  if (getLocalTime(&timeinfo)) {
    waktuTersinkron = true;
    shiftAktif = deteksiShiftWIB(timeinfo.tm_hour);
    shiftTerakhir = shiftAktif;
    Serial.printf("[NTP] Waktu WIB tersinkron: %02d:%02d:%02d | %s\n",
                  timeinfo.tm_hour, timeinfo.tm_min, timeinfo.tm_sec, shiftAktif.c_str());
  } else {
    waktuTersinkron = false;
    Serial.println("[NTP] Gagal sinkron waktu saat awal, akan dicoba ulang otomatis.");
  }
}

// ================= KONTROL ALARM LAMPU & BUZZER =================
void setAlarm(bool aktif) {
  digitalWrite(PIN_RELAY_ALARM, aktif ? RELAY_ON : RELAY_OFF);
  Serial.println(aktif ? "[ALARM] Sinyal Peringatan (Lampu & Buzzer 24V) NYALA!" : "[ALARM] Sinyal Peringatan MATI.");
}

// ================= FUNGSI KIRIM HEARTBEAT SAJA (TIAP 4 DETIK) =================
void kirimHeartbeat() {
  if (client.connected()) {
    String jsonPayload = "{\"heartbeat\":true}";
    client.publish(mqtt_topic, jsonPayload.c_str());
    Serial.println("[MQTT HEARTBEAT] " + jsonPayload);
    lastHeartbeatTime = millis();
  }
}

// ================= KIRIM SINYAL MULAI VALIDASI 3.0s (LANGSUNG SAAT TRIGGER MASUK) =================
void kirimStatusValidasiMulai() {
  if (client.connected()) {
    String jsonPayload = "{\"berhasil\":" + String(counterBerhasil) +
                         ",\"gagal\":" + String(counterGagal) +
                         ",\"gagal_beruntun\":" + String(gagalBeruntun) +
                         ",\"shift\":\"" + shiftAktif + "\"" +
                         ",\"status\":\"VALIDASI 3.0s\"" +
                         ",\"heartbeat\":false}";
    client.publish(mqtt_topic, jsonPayload.c_str());
    Serial.println("[MQTT VALIDASI] " + jsonPayload);
    lastHeartbeatTime = millis();
  }
}

// ================= FUNGSI KIRIM EVENT SIKLUS (HANYA SAAT ADA KEJADIAN) =================
void kirimEventSiklus(String statusTeks, unsigned long durasiMs) {
  if (client.connected()) {
    String jsonPayload = "{\"berhasil\":" + String(counterBerhasil) +
                         ",\"gagal\":" + String(counterGagal) +
                         ",\"gagal_beruntun\":" + String(gagalBeruntun) +
                         ",\"shift\":\"" + shiftAktif + "\"" +
                         ",\"status\":\"" + statusTeks + "\"";
    if (durasiMs > 0) {
      jsonPayload += ",\"durasi_ms\":" + String(durasiMs);
    }
    jsonPayload += ",\"heartbeat\":false}";

    bool ok = client.publish(mqtt_topic, jsonPayload.c_str());
    if (ok) {
      Serial.println("[MQTT EVENT] " + jsonPayload);
      lastHeartbeatTime = millis();
      if (perluSinkronOffline) {
        perluSinkronOffline = false;
        simpanCounterNVS();
      }
      return;
    }
  }

  // Jika sedang offline / gagal kirim, tandai agar otomatis disinkronkan begitu terhubung lagi
  if (!perluSinkronOffline) {
    perluSinkronOffline = true;
    simpanCounterNVS();
  }
  Serial.println("[MQTT OFFLINE] Data disimpan lokal & akan otomatis dikirim saat terhubung kembali.");
}

// ================= AKSI MUTE & RESET PENUH =================
void jalankanMuteAlarm(String pesanLCD, String eventMQTT) {
  gagalBeruntun = 0;
  statusSaatIni = "STANDBY";
  setAlarm(false);
  simpanCounterNVS();
  perbaruiStatusBawah(pesanLCD, WARNA_KUNING);
  resetMessageUntil = millis() + 1500;
  if (eventMQTT.length() > 0) {
    kirimEventSiklus(eventMQTT);
  }
  Serial.println("[MUTE] Alarm dimatikan via tombol/web");
}

void jalankanResetPenuh(String pesanLCD, String eventMQTT) {
  counterBerhasil = 0;
  counterGagal = 0;
  gagalBeruntun = 0;
  windowAktif = false;
  statusSaatIni = "STANDBY";
  setAlarm(false);
  simpanCounterNVS();
  perbaruiAngkaLCD();
  perbaruiStatusBawah(pesanLCD, WARNA_KUNING);
  resetMessageUntil = millis() + 1500;
  if (eventMQTT.length() > 0) {
    kirimEventSiklus(eventMQTT);
  }
  Serial.println("[RESET] Counter di-reset penuh via tombol/web");
}

// ================= CALLBACK PERINTAH DARI WEB =================
void mqttCallback(char* topic, byte* payload, unsigned int length) {
  String pesan = "";
  for (unsigned int i = 0; i < length; i++) {
    pesan += (char)payload[i];
  }
  pesan.trim();

  Serial.print("[MQTT CMD] ");
  Serial.print(topic);
  Serial.print(" -> ");
  Serial.println(pesan);

  if (pesan.equalsIgnoreCase("MUTE") || pesan.equalsIgnoreCase("MATIKAN_ALARM")) {
    jalankanMuteAlarm("ALARM MATI DARI WEB", "MUTE WEB");
  } else if (pesan.equalsIgnoreCase("RESET") || pesan.equalsIgnoreCase("RESET_COUNTER")) {
    jalankanResetPenuh("RESET DARI WEB", "RESET MANUAL");
  }
}

// ================= KONEKSI WIFI & MQTT NON-BLOCKING =================
void handleMQTT() {
  if (WiFi.status() != WL_CONNECTED) {
    unsigned long now = millis();
    if (now - lastWifiReconnectAttempt >= WIFI_RECONNECT_INTERVAL) {
      lastWifiReconnectAttempt = now;
      Serial.println("[WiFi] Tidak terhubung, mencoba sambung ulang di background...");
      WiFi.begin(ssid, password);
    }
    return;
  }

  if (!waktuTersinkron) {
    sinkronkanWaktuNTP();
  }

  if (!client.connected()) {
    unsigned long now = millis();
    if (now - lastMqttReconnectAttempt >= MQTT_RECONNECT_INTERVAL) {
      lastMqttReconnectAttempt = now;
      Serial.print("Menghubungkan ke HiveMQ...");
      String clientId = "ESP32_QC_MONITOR-" + String(random(0xffff), HEX);

      if (client.connect(clientId.c_str(), mqtt_user, mqtt_password)) {
        Serial.println(" [MQTT] Terhubung!");
        lastMqttReconnectAttempt = 0;
        client.subscribe(mqtt_cmd_topic);
        Serial.print("[MQTT SUB] ");
        Serial.println(mqtt_cmd_topic);
        if (perluSinkronOffline) {
          Serial.println("[MQTT SYNC] Mengirim otomatis data yang tercatat saat offline...");
          kirimEventSiklus("SYNC OFFLINE");
        } else {
          kirimHeartbeat();
        }
      } else {
        Serial.print(" Gagal, rc=");
        Serial.println(client.state());
      }
    }
  } else {
    client.loop();

    if (millis() - lastHeartbeatTime >= HEARTBEAT_INTERVAL) {
      kirimHeartbeat();
    }
  }
}

// ================= FUNGSI TAMPILAN LCD =================
void tampilkanStatusStandby() {
  if (WiFi.status() != WL_CONNECTED) {
    perbaruiStatusBawah("WIFI PUTUS - MODE LOKAL", WARNA_MERAH);
  } else {
    perbaruiStatusBawah("STANDBY / TUNGGU TRIG", WARNA_ABU);
  }
}

void perbaruiIndikatorKoneksiLCD(bool paksa) {
  int statusBaru = 0; // 0 = WiFi putus (Merah)
  if (WiFi.status() == WL_CONNECTED) {
    statusBaru = client.connected() ? 2 : 1; // 2 = MQTT Online (Hijau), 1 = WiFi OK / MQTT reconnect (Kuning)
  }

  if (!paksa && statusBaru == statusKoneksiTerakhir) return;
  int statusLama = statusKoneksiTerakhir;
  statusKoneksiTerakhir = statusBaru;

  uint16_t warnaDot = WARNA_MERAH;
  if (statusBaru == 2) {
    warnaDot = WARNA_HIJAU;
  } else if (statusBaru == 1) {
    warnaDot = WARNA_KUNING;
  }

  // Titik indikator status WiFi/MQTT di header biru (antara "QC COUNTER" dan "SHIFT")
  tft.fillCircle(175, 18, 7, WARNA_PUTIH);
  tft.fillCircle(175, 18, 5, warnaDot);

  // Perbarui teks standby bawah otomatis saat WiFi baru putus atau baru tersambung lagi
  if (!paksa && (statusLama == 0 || statusBaru == 0) && !windowAktif && resetMessageUntil == 0 && gagalBeruntun < BATAS_GAGAL_ALARM) {
    tampilkanStatusStandby();
  }
}

void perbaruiHeaderShiftLCD() {
  tft.fillRect(216, 4, 100, 28, WARNA_BIRU);
  tft.setTextWrap(false);
  tft.setTextColor(WARNA_KUNING);
  tft.setTextSize(2);
  int lebarTeks = shiftAktif.length() * 12;
  int posX = 310 - lebarTeks;
  if (posX < 218) posX = 218;
  tft.setCursor(posX, 11);
  tft.print(shiftAktif);
}

void tampilkanAngkaTengah(int angka, int boxX, int boxY, int boxW, int boxH, uint16_t warna) {
  tft.fillRect(boxX, boxY, boxW, boxH, WARNA_HITAM);
  String teks = String(angka);
  uint8_t ukuran = 6;
  if (teks.length() == 3) {
    ukuran = 5;
  } else if (teks.length() >= 4) {
    ukuran = 4;
  }

  int lebarTeks = teks.length() * 6 * ukuran;
  int tinggiTeks = 8 * ukuran;
  int posX = boxX + (boxW - lebarTeks) / 2;
  int posY = boxY + (boxH - tinggiTeks) / 2;

  tft.setTextWrap(false);
  tft.setTextColor(warna);
  tft.setTextSize(ukuran);
  tft.setCursor(posX, posY);
  tft.print(teks);
}

void perbaruiAngkaLCD() {
  tampilkanAngkaTengah(counterBerhasil, 17, 78, 131, 105, WARNA_HIJAU);
  tampilkanAngkaTengah(counterGagal, 172, 78, 131, 105, WARNA_MERAH);
}

void perbaruiStatusBawah(String pesan, uint16_t warna) {
  tft.fillRect(4, 194, 312, 42, WARNA_HITAM);
  tft.setTextWrap(false);
  tft.setTextColor(warna);
  uint8_t ukuran = (pesan.length() <= 24) ? 2 : 1;
  tft.setTextSize(ukuran);
  int lebarTeks = pesan.length() * 6 * ukuran;
  int posX = (320 - lebarTeks) / 2;
  if (posX < 8) posX = 8;
  int posY = (ukuran == 2) ? 207 : 211;
  tft.setCursor(posX, posY);
  tft.print(pesan);
}

void tampilkanSplashAwal() {
  tft.fillScreen(WARNA_PUTIH);
  tft.setTextWrap(false);
  tft.drawRect(8, 8, 304, 224, WARNA_BIRU);
  tft.drawRect(10, 10, 300, 220, WARNA_BIRU);

  // "QC MONITOR" = 10 karakter x 24px (size 4) = 240px -> tengah di x = 40
  tft.setTextColor(WARNA_MERAH);
  tft.setTextSize(4);
  tft.setCursor(40, 74);
  tft.print("QC MONITOR");

  tft.fillRect(45, 122, 230, 5, WARNA_BIRU);

  // "QUALITY CONTROL" = 15 karakter x 12px (size 2) = 180px -> tengah di x = 70
  tft.setTextColor(WARNA_HITAM);
  tft.setTextSize(2);
  tft.setCursor(70, 146);
  tft.print("QUALITY CONTROL");

  // "AUTOMATED SAMPLING SYSTEM" = 25 karakter x 6px (size 1) = 150px -> tengah di x = 85
  tft.setTextColor(WARNA_ABU);
  tft.setTextSize(1);
  tft.setCursor(85, 180);
  tft.print("AUTOMATED SAMPLING SYSTEM");
  delay(1500);
}

void tampilkanDashboardLCD() {
  tft.fillScreen(WARNA_HITAM);
  tft.setTextWrap(false);
  tft.drawRect(0, 0, 320, 240, WARNA_PUTIH);

  tft.fillRect(1, 1, 318, 35, WARNA_BIRU);
  tft.setTextColor(WARNA_PUTIH);
  tft.setTextSize(2);
  tft.setCursor(12, 11);
  tft.print("QC COUNTER");
  perbaruiIndikatorKoneksiLCD(true);
  perbaruiHeaderShiftLCD();

  tft.drawFastHLine(0, 36, 320, WARNA_PUTIH);

  // Box Berhasil (x=15..150, lebar dalam 133px)
  tft.drawRect(15, 45, 135, 140, WARNA_HIJAU);
  tft.fillRect(16, 46, 133, 30, WARNA_HIJAU);
  tft.setTextColor(WARNA_HITAM);
  tft.setTextSize(2);
  tft.setCursor(34, 53);
  tft.print("BERHASIL");

  // Box Gagal (x=170..305, lebar dalam 133px)
  tft.drawRect(170, 45, 135, 140, WARNA_MERAH);
  tft.fillRect(171, 46, 133, 30, WARNA_MERAH);
  tft.setTextColor(WARNA_PUTIH);
  tft.setTextSize(2);
  tft.setCursor(207, 53);
  tft.print("GAGAL");

  perbaruiAngkaLCD();
  tampilkanStatusStandby();
}

// ================= CEK PERGANTIAN SHIFT & AUTO-RESET COUNTER =================
void handlePergantianShift(unsigned long now) {
  if (now - lastShiftCheckTime < SHIFT_CHECK_INTERVAL) return;
  lastShiftCheckTime = now;

  if (WiFi.status() != WL_CONNECTED) return;

  struct tm timeinfo;
  if (!getLocalTime(&timeinfo)) return;

  waktuTersinkron = true;
  String shiftTerdeteksi = deteksiShiftWIB(timeinfo.tm_hour);

  if (shiftTerakhir == "") {
    shiftTerakhir = shiftTerdeteksi;
    shiftAktif = shiftTerdeteksi;
    perbaruiHeaderShiftLCD();
    return;
  }

  if (shiftTerdeteksi != shiftTerakhir) {
    shiftAktif = shiftTerdeteksi;
    shiftTerakhir = shiftTerdeteksi;

    counterBerhasil = 0;
    counterGagal = 0;
    gagalBeruntun = 0;
    windowAktif = false;
    statusSaatIni = "STANDBY";

    setAlarm(false);
    simpanCounterNVS();
    perbaruiHeaderShiftLCD();
    perbaruiAngkaLCD();
    perbaruiStatusBawah("GANTI " + shiftAktif + " - RESET", WARNA_CYAN);
    kirimEventSiklus("AUTO RESET SHIFT");
    resetMessageUntil = now + 2000;
    Serial.println("[SHIFT] Pergantian shift terdeteksi -> " + shiftAktif + " (counter di-reset otomatis)");
  }
}

// ================= SETUP =================
void setup() {
  Serial.begin(115200);

  pinMode(PIN_RELAY_ALARM, OUTPUT);
  setAlarm(false);

  pinMode(PIN_PROX_TURUN, INPUT_PULLUP);
  pinMode(PIN_TRIG_MESIN, INPUT_PULLUP);
  pinMode(PIN_BTN_MUTE, INPUT_PULLUP);

  tft.init(240, 320);
  tft.setSPISpeed(20000000);
  tft.setRotation(1);
  tft.invertDisplay(false);

  tampilkanSplashAwal();

  tft.fillScreen(WARNA_HITAM);
  tft.setTextWrap(false);
  tft.setTextColor(WARNA_PUTIH);
  tft.setTextSize(2);
  tft.setCursor(34, 112);
  tft.print("Menghubungkan WiFi...");

  WiFi.mode(WIFI_STA);
  WiFi.begin(ssid, password);
  unsigned long wifiStart = millis();
  while (WiFi.status() != WL_CONNECTED && (millis() - wifiStart < WIFI_CONNECT_TIMEOUT_MS)) {
    delay(250);
    Serial.print(".");
  }

  tft.fillScreen(WARNA_HITAM);
  if (WiFi.status() == WL_CONNECTED) {
    tft.setCursor(70, 112);
    tft.setTextColor(WARNA_HIJAU);
    tft.print("WiFi Terhubung!");
    Serial.println("\nWiFi Terhubung!");
    sinkronkanWaktuNTP();
  } else {
    tft.setCursor(40, 100);
    tft.setTextColor(WARNA_KUNING);
    tft.print("WiFi Tidak Terhubung");
    tft.setCursor(52, 126);
    tft.setTextColor(WARNA_PUTIH);
    tft.print("Lanjut Mode Lokal!");
    Serial.println("\n[WiFi] Belum terhubung (timeout 10s) -> Alat tetap beroperasi lokal!");
    lastWifiReconnectAttempt = millis();
  }

  muatCounterNVS();
  delay(800);

  espClient.setInsecure();
  client.setServer(mqtt_server, mqtt_port);
  client.setCallback(mqttCallback);

  tampilkanDashboardLCD();
}

// ================= LOOP UTAMA =================
void loop() {
  unsigned long now = millis();

  // Kelola koneksi MQTT & heartbeat berkala + perbarui dot indikator WiFi/MQTT di LCD
  handleMQTT();
  perbaruiIndikatorKoneksiLCD(false);

  // Cek pergantian shift otomatis berdasarkan jam WIB & reset counter lokal saat berganti shift
  handlePergantianShift(now);

  // Kembalikan teks status bawah setelah pesan reset/mute/shift tampil sebentar (non-blocking)
  if (resetMessageUntil > 0 && now >= resetMessageUntil) {
    resetMessageUntil = 0;
    tampilkanStatusStandby();
  }

  // 1. Tombol Tunggal GPIO 25: Tekan Singkat = Mute Buzzer, Tekan Lama (>=1.5s) = Reset Penuh
  bool btnMuteRawLow = (digitalRead(PIN_BTN_MUTE) == LOW);
  if (btnMuteRawLow && !btnMuteSedangDitekan && (now - lastBtnMuteChangeTime >= BUTTON_DEBOUNCE_MS)) {
    lastBtnMuteChangeTime = now;
    btnMuteSedangDitekan = true;
    btnMuteLongTriggered = false;
    btnMutePressStart = now;
  } else if (btnMuteSedangDitekan && btnMuteRawLow && !btnMuteLongTriggered) {
    if (now - btnMutePressStart >= LONG_PRESS_RESET_MS) {
      btnMuteLongTriggered = true;
      jalankanResetPenuh("COUNTER DI-RESET!", "RESET MANUAL");
    }
  } else if (btnMuteSedangDitekan && !btnMuteRawLow && (now - lastBtnMuteChangeTime >= BUTTON_DEBOUNCE_MS)) {
    lastBtnMuteChangeTime = now;
    btnMuteSedangDitekan = false;
    if (!btnMuteLongTriggered) {
      jalankanMuteAlarm("BUZZER DIMATIKAN!", "MUTE");
    }
  }

  // 2. Baca Sinyal Trigger Mesin (GPIO 27, edge falling / aktif LOW) dengan debounce
  bool currentTriggerState = digitalRead(PIN_TRIG_MESIN);
  if (prevTriggerState == HIGH && currentTriggerState == LOW) {
    if (now - lastTriggerDebounceTime >= TRIGGER_DEBOUNCE_MS) {
      lastTriggerDebounceTime = now;
      prevTriggerState = LOW;
      if (!windowAktif) {
        windowAktif = true;
        windowStartTime = now;
        statusSaatIni = "VALIDASI 3.0s...";
        perbaruiStatusBawah("TRIGGER! CEK PROX 3.0s", WARNA_KUNING);
        kirimStatusValidasiMulai();
        Serial.println("[TRIG] Sinyal mesin masuk -> Jendela validasi 3.0s dibuka");
      }
    }
  } else if (currentTriggerState == HIGH) {
    prevTriggerState = HIGH;
  }

  // 3. Jika jendela validasi aktif: cek sensor proximity (debounce) atau timeout 3.0 detik
  if (windowAktif) {
    bool sensorAktif = (digitalRead(PIN_PROX_TURUN) == LOW);

    // Sensor mendeteksi sampel dalam rentang waktu validasi (dengan debounce)
    if (sensorAktif && (now - lastSensorDebounceTime >= SENSOR_DEBOUNCE_MS)) {
      lastSensorDebounceTime = now;
      unsigned long durasiDeteksiMs = now - windowStartTime;
      if (durasiDeteksiMs == 0) durasiDeteksiMs = 1;
      windowAktif = false;
      counterBerhasil++;
      gagalBeruntun = 0;
      statusSaatIni = "SAMPLE TERDETEKSI";

      setAlarm(false);
      simpanCounterNVS();
      perbaruiAngkaLCD();
      perbaruiStatusBawah("SAMPLE TERDETEKSI: +1", WARNA_HIJAU);
      kirimEventSiklus("SAMPLE TERDETEKSI", durasiDeteksiMs);
      Serial.println("[OK] Sampel terdeteksi dalam window 3.0s");
    }
    // Waktu tunggu 3.0 detik habis (timeout) tanpa ada deteksi sampel
    else if (now - windowStartTime >= VALIDATION_WINDOW_MS) {
      windowAktif = false;
      counterGagal++;
      gagalBeruntun++;
      statusSaatIni = "GAGAL";

      if (gagalBeruntun >= BATAS_GAGAL_ALARM) {
        setAlarm(true);
        perbaruiStatusBawah("ALARM! GAGAL >= 2x", WARNA_MERAH);
      } else {
        perbaruiStatusBawah("GAGAL (" + String(gagalBeruntun) + "/2)", WARNA_KUNING);
      }

      simpanCounterNVS();
      perbaruiAngkaLCD();
      kirimEventSiklus("GAGAL", VALIDATION_WINDOW_MS);
      Serial.println("[TIMEOUT] 3.0s habis tanpa deteksi -> Gagal +1");
    }
  }
}

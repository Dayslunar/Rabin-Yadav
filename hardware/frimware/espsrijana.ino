/*
  Srijana - MAIN ESP32 (ESP32 Dev Board), version 3
  - 10 LEDs: 3 status LEDs (listening / thinking / speaking) + 7 lights
             (study, bedroom, kitchen on GPIOs; hall, porch, garden, desk on a PCF8574 I2C expander)
  - fan (PWM) and DC motor (PWM), beeper, OLED, GPS (NEO-6M)
  - INMP441 microphone and MAX98357A speaker amplifier, streamed live to srijana.py over Wi-Fi
  - Wi-Fi that survives phone hotspots: remembers 2 networks, reconnects by itself, answers to
    http://srijana.local and to /whoami so the laptop can find it even when the hotspot changes its IP.

  PHONE HOTSPOT: it must be 2.4 GHz (turn on "Maximize compatibility" / "Extended compatibility").

  Libraries (Library Manager): Adafruit SSD1306 (or Adafruit SH110X), Adafruit GFX Library, TinyGPSPlus
  Board: "ESP32 Dev Module"   Partition Scheme: "Huge APP" if USE_BT is 1
  Works with arduino-esp32 core 2.x and 3.x.
*/
#include <WiFi.h>
#include <WiFiMulti.h>
#include <WebServer.h>
#include <ESPmDNS.h>
#include <Wire.h>
#include <Adafruit_GFX.h>
#define OLED_SH1106 0   // 0 = SSD1306 screen, 1 = SH1106 screen (many 1.3 inch screens are SH1106)
#if OLED_SH1106
  #include <Adafruit_SH110X.h>
  #define OLED_WHITE SH110X_WHITE
  Adafruit_SH1106G oled(128, 64, &Wire, -1);
  #define OLED_BEGIN() oled.begin(0x3C, true)
#else
  #include <Adafruit_SSD1306.h>
  #define OLED_WHITE SSD1306_WHITE
  Adafruit_SSD1306 oled(128, 64, &Wire, -1);
  #define OLED_BEGIN() oled.begin(SSD1306_SWITCHCAPVCC, 0x3C)
#endif
#include <TinyGPSPlus.h>
#include <driver/i2s.h>
#include <math.h>

// ================= SETTINGS =================
// The board tries every network below and joins the strongest one it can see.
const char* WIFI1_SSID = "PIG";          // your phone hotspot name (2.4 GHz!)
const char* WIFI1_PASS = "rabin1444";    // its password
const char* WIFI2_SSID = "";             // optional second network (home Wi-Fi). "" = not used
const char* WIFI2_PASS = "";
#define USE_BT 0                     // 1 = also accept Bluetooth commands (can make audio choppy)
const bool CHIME_ON_LISTEN = false;
const int  SPK_VOLUME = 6000;        // loudness of test tones (0..20000)
const int  SPK_GAIN_PCT = 100;       // loudness of Srijana's voice: 100 = normal, 150 = louder
const int  MIC_SHIFT = 14;           // lower = louder microphone (11..16)
const unsigned long PING_TIMEOUT = 8000;
const bool ALARM_LIGHTS_OFF = true;    // true = an alarm switches every light, the fan and the motor off
// ---- optional presence sensor (PIR HC-SR501 or IR obstacle sensor) ----
const bool USE_PRESENCE = false;             // true = a sensor on PRESENCE_PIN switches light(s) on when someone is there and off when nobody is
const uint8_t PRESENCE_PIN = 35;             // sensor OUT wire (GPIO 35 is free and input-only)
const bool PRESENCE_ACTIVE_HIGH = true;      // PIR HC-SR501: true.  FC-51 IR obstacle module: false (its output goes LOW when it sees something)
const unsigned long PRESENCE_OFF_AFTER = 30000;   // lights go off after this many ms without detection
const uint8_t PRESENCE_MASK = 0b0000001;     // which lights follow the sensor: bit0 study, bit1 bedroom, bit2 kitchen, bit3 hall, bit4 porch, bit5 garden, bit6 desk
const bool ALARM_BEEP_PULSED = false;  // false = intruder beeper beeps continuously (true = pulses, cooler for the buzzer)

// ================= PINS =================
const uint8_t LIGHT_PIN     = 13;    // study light (the 6 white LEDs)
const uint8_t BEDROOM_PIN   = 14;    // NEW: bedroom light
const uint8_t KITCHEN_PIN   = 15;    // NEW: kitchen light (may blink for a moment at power-on)
const uint8_t LISTENING_PIN = 25;
const uint8_t THINKING_PIN  = 26;
const uint8_t SPEAKING_PIN  = 27;
const uint8_t BEEPER_PIN    = 5;
const uint8_t FAN_PIN       = 4;     // fan (PWM)        -> MOSFET gate
const uint8_t MOTOR_PIN     = 2;     // DC motor (PWM)   -> MOSFET gate
const uint8_t PCF_ADDR      = 0x20;  // LED expander PCF8574 (use 0x38 if your chip is a PCF8574A)
const int OLED_SDA = 21, OLED_SCL = 22;
const int GPS_RX = 16, GPS_TX = 17;
const int MIC_SCK = 32, MIC_WS = 33, MIC_SD = 34;
const int SPK_BCLK = 18, SPK_LRC = 19, SPK_DIN = 23;

const i2s_port_t MIC_PORT = I2S_NUM_0;
const i2s_port_t SPK_PORT = I2S_NUM_1;
const int RATE = 16000;

// ================= core 2.x / 3.x helpers =================
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  #define PWM_ATTACH(pin, ch) ledcAttach(pin, 5000, 8)
  #define PWM_WRITE(pin, ch, v) ledcWrite(pin, v)
  #define ACCEPT(s) (s).accept()
#else
  #define PWM_ATTACH(pin, ch) do { ledcSetup(ch, 5000, 8); ledcAttachPin(pin, ch); } while (0)
  #define PWM_WRITE(pin, ch, v) ledcWrite(ch, v)
  #define ACCEPT(s) (s).available()
#endif

#if USE_BT
  #include <BluetoothSerial.h>
  BluetoothSerial BT;
#endif

// ================= GLOBALS =================
enum State { IDLE, LISTENING, THINKING, SPEAKING };
const char* STATE_NAME[] = {"idle", "listening", "thinking", "speaking"};
#define NLIGHTS 7
// lights 0-2 are on GPIOs; lights 3-6 are on the PCF8574 expander (pins P0-P3). Rename them as you like.
const char* LIGHT_NAMES[NLIGHTS] = {"study", "bedroom", "kitchen", "hall", "porch", "garden", "desk"};
const int8_t LIGHT_PINS[NLIGHTS] = {LIGHT_PIN, BEDROOM_PIN, KITCHEN_PIN, -1, -1, -1, -1};

WebServer server(80);
WiFiMulti wifiMulti;
WiFiServer micServer(81), spkServer(82);   // live audio: mic out (81), speaker in (82)
TinyGPSPlus gps;
HardwareSerial gpsSerial(2);
SemaphoreHandle_t spkLock;

State state = IDLE;
bool lightState[NLIGHTS] = {};
uint8_t fanSpeed = 0, motorSpeed = 0;
bool pcfOk = false;
uint8_t pcfBits = 0xFF;      // 1 = LED off (an expander LED lights when its pin goes LOW)
bool oledOk = false, micOk = false, spkOk = false;
bool laptopOnline = false, mdnsOn = false;
volatile bool recordBusy = false;
volatile int micLevel = 0;
unsigned long lastPing = 0, lastWifiTry = 0, lastDraw = 0, msgUntil = 0;
String oledMsg = "";

// ---- security alarm ----
// While the alarm is on: every light, the fan, the motor and the status LEDs are OFF and the beeper sounds.
// "intruder" = beeper ON non-stop (loudest).  "help" = fast pulses (so it sounds different).
const char* ALARM_KEY = "";          // "" = anyone on the Wi-Fi can disarm; otherwise disarm needs ?key=...
volatile bool alarmOn = false;
String alarmType = "";
String alarmWhy = "";
unsigned long alarmSince = 0;
// status text pushed by srijana.py through /sys (shown on the display's "system check" page)
String sysCam = "?", sysVoice = "?", sysAi = "";

// ================= OUTPUTS =================
void pcfWrite() {
  if (!pcfOk) return;
  Wire.beginTransmission(PCF_ADDR);
  Wire.write(pcfBits);
  Wire.endTransmission();
}

void setLightN(int i, bool on) {
  lightState[i] = on;
  if (LIGHT_PINS[i] >= 0) {
    digitalWrite(LIGHT_PINS[i], on ? HIGH : LOW);
  } else {
    uint8_t bit = i - 3;
    if (on) pcfBits &= ~(1 << bit); else pcfBits |= (1 << bit);
    pcfWrite();
  }
}
void setLight(bool on) { setLightN(0, on); }

void setFan(int v)   { fanSpeed   = constrain(v, 0, 255); PWM_WRITE(FAN_PIN, 0, fanSpeed); }
void setMotor(int v) { motorSpeed = constrain(v, 0, 255); PWM_WRITE(MOTOR_PIN, 1, motorSpeed); }

void beep(int times, int ms) {
  times = constrain(times, 1, 5);
  ms = constrain(ms, 20, 500);
  for (int i = 0; i < times; i++) {
    digitalWrite(BEEPER_PIN, HIGH); delay(ms);
    digitalWrite(BEEPER_PIN, LOW);
    if (i < times - 1) delay(ms);
  }
}

void playTone(int freq, int ms) {
  if (!spkOk) return;
  freq = constrain(freq, 100, 6000);
  ms = constrain(ms, 20, 1500);
  const int n = RATE * ms / 1000;
  int16_t buf[128 * 2];
  float phase = 0, step = 2.0f * PI * freq / RATE;
  int done = 0;
  size_t w;
  while (done < n) {
    int chunk = min(128, n - done);
    for (int i = 0; i < chunk; i++) {
      int k = done + i;
      float env = min(1.0f, min(k, n - k) / 160.0f);
      int16_t s = (int16_t)(sinf(phase) * SPK_VOLUME * env);
      phase += step; if (phase > 2 * PI) phase -= 2 * PI;
      buf[2 * i] = buf[2 * i + 1] = s;
    }
    xSemaphoreTake(spkLock, portMAX_DELAY);
    i2s_write(SPK_PORT, buf, chunk * 4, &w, portMAX_DELAY);
    xSemaphoreGive(spkLock);
    done += chunk;
  }
  xSemaphoreTake(spkLock, portMAX_DELAY);
  i2s_zero_dma_buffer(SPK_PORT);
  xSemaphoreGive(spkLock);
}

void setState(State s) {
  if (s == LISTENING && state != LISTENING && CHIME_ON_LISTEN) playTone(880, 60);
  state = s;
  bool on = !alarmOn;                       // during an alarm the status LEDs stay off
  digitalWrite(LISTENING_PIN, (on && s == LISTENING) ? HIGH : LOW);
  digitalWrite(THINKING_PIN,  (on && s == THINKING)  ? HIGH : LOW);
  digitalWrite(SPEAKING_PIN,  (on && s == SPEAKING)  ? HIGH : LOW);
}

// ---------- alarm ----------
void startAlarm(const String& type, const String& why) {
  bool first = !alarmOn;
  alarmType = (type == "help") ? "help" : "intruder";
  alarmWhy = why.substring(0, 24);
  if (!first) return;                       // already ringing: just keep it going
  alarmOn = true;
  alarmSince = millis();
  if (ALARM_LIGHTS_OFF) {
    for (int i = 0; i < NLIGHTS; i++) setLightN(i, false);   // all 7 lights off
    setFan(0);
    setMotor(0);
  }
  digitalWrite(LISTENING_PIN, LOW);         // all 3 status LEDs off
  digitalWrite(THINKING_PIN, LOW);
  digitalWrite(SPEAKING_PIN, LOW);
  msgUntil = 0;
}

void stopAlarm() {
  alarmOn = false;
  digitalWrite(BEEPER_PIN, LOW);
  setState(state);                          // status LEDs come back
}

// Called from loop(): sounds the beeper without blocking anything.
void alarmTick() {
  if (!alarmOn) return;
  bool on;
  if (alarmType == "help") on = (millis() / 150) % 2 == 0;   // fast pulses
  else if (ALARM_BEEP_PULSED) on = (millis() % 1000) < 700;   // pulsed: does not overheat the buzzer
  else on = true;                                             // steady, loudest
  digitalWrite(BEEPER_PIN, on ? HIGH : LOW);
}

// action: on / off / toggle / status
bool nextState(bool cur, const String& a) {
  if (a == "on") return true;
  if (a == "off") return false;
  if (a == "toggle") return !cur;
  return cur;
}

// name: a light (study, bedroom, kitchen, hall, porch, garden, desk), fan, motor, buzzer, or all (lights + fan)
String control(String name, String action) {
  name.toLowerCase(); action.toLowerCase();
  if (alarmOn && ALARM_LIGHTS_OFF) return "ALARM is on - everything stays off until it is disarmed.";
  String out;
  bool all = name == "all";
  for (int i = 0; i < NLIGHTS; i++) {
    if (all || name == LIGHT_NAMES[i]) {
      setLightN(i, nextState(lightState[i], action));
      out += String(LIGHT_NAMES[i]) + " light " + (lightState[i] ? "ON. " : "OFF. ");
    }
  }
  if (all || name == "fan") {
    bool on = nextState(fanSpeed > 0, action);
    if (on && fanSpeed == 0) setFan(255);
    if (!on) setFan(0);
    out += String("fan ") + (fanSpeed > 0 ? "ON. " : "OFF. ");
  }
  if (name == "motor") {
    bool on = nextState(motorSpeed > 0, action);
    if (on && motorSpeed == 0) setMotor(255);
    if (!on) setMotor(0);
    out += String("motor ") + (motorSpeed > 0 ? "ON. " : "OFF. ");
  }
  if (name == "buzzer") {
    if (action == "off") digitalWrite(BEEPER_PIN, LOW);
    else beep(3, 120);
    out += "beeper done. ";
  }
  return out.length() ? out : "Unknown device";
}

// ================= LIVE AUDIO TASKS =================
// Microphone: whoever connects to port 81 gets 16 kHz, 16-bit, mono audio.
// This task is the ONLY reader of the microphone, so the level meter and the stream never fight.
void micTask(void*) {
  static int32_t in[256];
  static int16_t out[256];
  WiFiClient c;
  for (;;) {
    if (!c || !c.connected()) {
      if (c) c.stop();
      c = ACCEPT(micServer);
      if (c) c.setNoDelay(true);
    }
    if (!micOk || recordBusy) { vTaskDelay(20 / portTICK_PERIOD_MS); continue; }
    size_t br = 0;
    i2s_read(MIC_PORT, in, sizeof(in), &br, 50 / portTICK_PERIOD_MS);
    int n = br / 4;
    if (n <= 0) continue;
    double sum = 0;
    for (int i = 0; i < n; i++) {
      int32_t s = in[i] >> MIC_SHIFT;
      sum += (double)s * s;
      out[i] = (int16_t)constrain(s, -32768, 32767);
    }
    int lvl = constrain((int)(sqrt(sum / n) / 40.0), 0, 100);
    micLevel = (micLevel * 3 + lvl) / 4;
    if (c && c.connected()) {
      if (c.write((uint8_t*)out, n * 2) == 0) c.stop();
    }
  }
}

// Speaker: 16 kHz, 16-bit, mono audio sent to port 82 is played on the amplifier.
void spkTask(void*) {
  static int16_t buf16[512];
  static int16_t stereo[1024];
  uint8_t* buf = (uint8_t*)buf16;
  for (;;) {
    WiFiClient c = ACCEPT(spkServer);
    if (!c) { vTaskDelay(20 / portTICK_PERIOD_MS); continue; }
    c.setNoDelay(true);
    size_t have = 0;
    unsigned long lastData = millis();
    while (c.connected() || c.available()) {
      int n = c.available() ? c.read(buf + have, sizeof(buf16) - have) : 0;
      if (n <= 0) {
        if (millis() - lastData > 5000) break;
        vTaskDelay(2 / portTICK_PERIOD_MS);
        continue;
      }
      lastData = millis();
      have += n;
      size_t cnt = have / 2;
      for (size_t i = 0; i < cnt; i++) {
        int v = constrain((int)buf16[i] * SPK_GAIN_PCT / 100, -32768, 32767);
        stereo[2 * i] = stereo[2 * i + 1] = (int16_t)v;
      }
      size_t w;
      if (spkOk) {
        xSemaphoreTake(spkLock, portMAX_DELAY);
        i2s_write(SPK_PORT, stereo, cnt * 4, &w, portMAX_DELAY);
        xSemaphoreGive(spkLock);
      }
      if (have & 1) { buf[0] = buf[cnt * 2]; have = 1; } else have = 0;
    }
    if (spkOk) {
      xSemaphoreTake(spkLock, portMAX_DELAY);
      i2s_zero_dma_buffer(SPK_PORT);
      xSemaphoreGive(spkLock);
    }
    c.stop();
  }
}

void wavHeader(uint8_t* h, uint32_t dataLen) {
  uint32_t riff = dataLen + 36, rate = RATE, byteRate = RATE * 2, fmtLen = 16;
  uint16_t pcm = 1, ch = 1, align = 2, bits = 16;
  memcpy(h, "RIFF", 4);  memcpy(h + 4, &riff, 4);   memcpy(h + 8, "WAVEfmt ", 8);
  memcpy(h + 16, &fmtLen, 4); memcpy(h + 20, &pcm, 2); memcpy(h + 22, &ch, 2);
  memcpy(h + 24, &rate, 4);   memcpy(h + 28, &byteRate, 4);
  memcpy(h + 32, &align, 2);  memcpy(h + 34, &bits, 2);
  memcpy(h + 36, "data", 4); memcpy(h + 40, &dataLen, 4);
}

// ================= WEB HANDLERS =================
void touch() { lastPing = millis(); }
int  argInt(const char* k, int def) { return server.hasArg(k) ? server.arg(k).toInt() : def; }

String gpsJson() {
  bool valid = gps.location.isValid() && gps.location.age() < 10000;
  String j = String("{\"valid\":") + (valid ? "true" : "false");
  if (valid) {
    j += ",\"lat\":" + String(gps.location.lat(), 6) + ",\"lon\":" + String(gps.location.lng(), 6);
    if (gps.altitude.isValid()) j += ",\"alt\":" + String(gps.altitude.meters(), 1);
    if (gps.speed.isValid())    j += ",\"speed_kmh\":" + String(gps.speed.kmph(), 1);
  }
  j += ",\"sats\":" + String(gps.satellites.isValid() ? gps.satellites.value() : 0) + "}";
  return j;
}

void handleRoot() {
  // R"HTML( ... )HTML" so the )" inside the page cannot end the text early
  String html = R"HTML(<html><head><meta name=viewport content='width=device-width,initial-scale=1'></head>
<body style='font-family:sans-serif;text-align:center'><h2>ESP32 Srijana</h2>
<script>function c(u){fetch(u).then(r=>r.text()).then(t=>document.getElementById('o').innerText=t)}</script>)HTML";
  const char* names[] = {"study", "bedroom", "kitchen", "hall", "porch", "garden", "desk", "fan", "motor", "buzzer", "all"};
  for (const char* n : names) {
    String s = n;
    String base = "c('/device?name=" + s + "&action=";
    html += "<p><b>" + s + "</b></p>"
            "<button onclick=\"" + base + "on')\">ON</button> "
            "<button onclick=\"" + base + "off')\">OFF</button> "
            "<button onclick=\"" + base + "toggle')\">TOGGLE</button>";
  }
  html += R"HTML(<p><b>Sound</b></p>
<button onclick="c('/tone?f=880&ms=300')">SPEAKER TEST</button>
<p><b>Info</b></p>
<button onclick="c('/status')">STATUS</button> <button onclick="c('/gps')">GPS</button> <button onclick="c('/mic')">MIC</button>
<pre id=o></pre></body></html>)HTML";
  server.send(200, "text/html", html);
}

void handleStatus() {
  String j = String("{\"led\":") + (lightState[0] ? "true" : "false");
  for (int i = 0; i < NLIGHTS; i++) j += String(",\"") + LIGHT_NAMES[i] + "\":" + (lightState[i] ? "true" : "false");
  j += String(",\"fan\":") + (fanSpeed > 0 ? "true" : "false") + ",\"fan_speed\":" + String((int)fanSpeed) +
       ",\"motor\":" + String((int)motorSpeed) + ",\"state\":\"" + STATE_NAME[state] + "\"" +
       ",\"laptop\":" + (laptopOnline ? "true" : "false") + ",\"mic\":" + String((int)micLevel) +
       ",\"alarm\":" + (alarmOn ? "\"" + alarmType + "\"" : String("false")) +
       ",\"rssi\":" + String(WiFi.RSSI()) + ",\"gps\":" + gpsJson() + "}";
  server.send(200, "application/json", j);
}

void handleRecord() {
  if (!micOk) { server.send(503, "text/plain", "Microphone not ready"); return; }
  int sec = constrain(argInt("sec", 3), 1, 8);
  uint32_t dataLen = (uint32_t)sec * RATE * 2;
  uint8_t hdr[44];
  wavHeader(hdr, dataLen);
  recordBusy = true;                 // the mic task steps aside while we record
  delay(80);
  WiFiClient client = server.client();
  server.setContentLength(dataLen + 44);
  server.send(200, "audio/wav", "");
  client.write(hdr, 44);
  int32_t in[256];
  int16_t out[256];
  uint32_t sent = 0;
  while (sent < dataLen && client.connected()) {
    size_t br = 0;
    i2s_read(MIC_PORT, in, sizeof(in), &br, 100 / portTICK_PERIOD_MS);
    int n = br / 4;
    if (n <= 0) continue;
    if ((uint32_t)n * 2 > dataLen - sent) n = (dataLen - sent) / 2;
    for (int i = 0; i < n; i++) out[i] = (int16_t)constrain(in[i] >> MIC_SHIFT, -32768, 32767);
    client.write((uint8_t*)out, n * 2);
    sent += n * 2;
  }
  recordBusy = false;
}

void setupRoutes() {
  server.on("/", handleRoot);
  server.on("/device", []() {
    server.send(200, "text/plain", control(server.arg("name"), server.arg("action")));
  });
  server.on("/on",     []() { server.send(200, "text/plain", control("study", "on")); });
  server.on("/off",    []() { server.send(200, "text/plain", control("study", "off")); });
  server.on("/toggle", []() { server.send(200, "text/plain", control("study", "toggle")); });
  server.on("/status", handleStatus);
  server.on("/ping",   []() { touch(); server.send(200, "text/plain", "pong"); });
  server.on("/gps",    []() { server.send(200, "application/json", gpsJson()); });

  server.on("/state/listening", []() { touch(); setState(LISTENING); server.send(200, "text/plain", "OK"); });
  server.on("/state/thinking",  []() { touch(); setState(THINKING);  server.send(200, "text/plain", "OK"); });
  server.on("/state/speaking",  []() { touch(); setState(SPEAKING);  server.send(200, "text/plain", "OK"); });
  server.on("/state/idle",      []() { touch(); setState(IDLE);      server.send(200, "text/plain", "OK"); });

  server.on("/whoami", []() { server.send(200, "text/plain", "srijana-main"); });
  server.on("/fan", []() {
    if (!alarmOn && server.hasArg("speed")) setFan(argInt("speed", 0));
    server.send(200, "text/plain", "Fan " + String(fanSpeed));
  });
  server.on("/fan/on",  []() { if (!alarmOn) setFan(255); server.send(200, "text/plain", "Fan " + String(fanSpeed)); });
  server.on("/fan/off", []() { setFan(0);   server.send(200, "text/plain", "Fan 0"); });
  server.on("/motor", []() {
    if (!alarmOn && server.hasArg("speed")) setMotor(argInt("speed", 0));
    server.send(200, "text/plain", "Motor " + String(motorSpeed));
  });
  server.on("/motor/on",  []() { if (!alarmOn) setMotor(255); server.send(200, "text/plain", "Motor " + String(motorSpeed)); });
  server.on("/motor/off", []() { setMotor(0);   server.send(200, "text/plain", "Motor 0"); });

  // ---- security alarm ----
  //   /alarm?type=intruder&why=unknown%20face     start (type = intruder or help)
  //   /alarm?type=off                              disarm  (needs &key=... if ALARM_KEY is set)
  server.on("/alarm", []() {
    String t = server.arg("type");
    t.toLowerCase();
    if (t == "off") {
      if (ALARM_KEY[0] && server.arg("key") != ALARM_KEY) { server.send(401, "text/plain", "wrong key"); return; }
      stopAlarm();
      server.send(200, "text/plain", "Alarm off");
    } else {
      startAlarm(t, server.arg("why"));
      server.send(200, "text/plain", "ALARM " + alarmType);
    }
  });
  // the laptop program tells the display what is working (cam=on/off/error, voice=ok/off, ai=text)
  server.on("/sys", []() {
    touch();
    if (server.hasArg("cam"))   sysCam = server.arg("cam").substring(0, 8);
    if (server.hasArg("voice")) sysVoice = server.arg("voice").substring(0, 8);
    if (server.hasArg("ai"))    sysAi = server.arg("ai").substring(0, 20);
    server.send(200, "text/plain", "OK");
  });

  server.on("/beep", []() { if (!alarmOn) beep(argInt("n", 1), argInt("ms", 120)); server.send(200, "text/plain", "Beep"); });
  server.on("/tone", []() { playTone(argInt("f", 440), argInt("ms", 300)); server.send(200, "text/plain", "Tone"); });

  server.on("/mic", []() { server.send(200, "application/json", "{\"level\":" + String(micLevel) + "}"); });
  server.on("/record.wav", handleRecord);

  server.on("/text", []() {
    oledMsg = server.arg("msg").substring(0, 150);
    msgUntil = millis() + constrain(3000 + oledMsg.length() * 70, 3000, 12000);
    server.send(200, "text/plain", "OK");
  });
  server.onNotFound([]() { server.send(404, "text/plain", "Not found"); });
  server.begin();
}

// ================= BLUETOOTH (optional) =================
#if USE_BT
void handleBluetooth() {
  if (!BT.available()) return;
  String cmd = BT.readStringUntil('\n');
  cmd.trim(); cmd.toLowerCase();
  if (cmd.length() == 0) return;
  int sp = cmd.indexOf(' ');
  if (sp < 0) {                              // old style: ON / OFF / TOGGLE / 1 / 0 = study light
    if (cmd == "1") cmd = "on";
    if (cmd == "0") cmd = "off";
    BT.println(control("study", cmd));
  } else {
    BT.println(control(cmd.substring(0, sp), cmd.substring(sp + 1)));   // e.g. "fan on", "all off"
  }
}
#else
void handleBluetooth() {}
#endif

// ================= OLED =================
const char* okStr(bool b) { return b ? "ok" : "FAIL"; }

// Flashing full-screen warning while the alarm is ringing.
void drawAlarmScreen() {
  bool inv = (millis() / 500) % 2 == 0;
  if (inv) oled.fillRect(0, 0, 128, 64, OLED_WHITE);
  oled.setTextColor(inv ? 0 : OLED_WHITE);
  oled.setTextSize(2);
  oled.setCursor(10, 2);  oled.print(alarmType == "help" ? "HELP!" : "ALARM!");
  oled.setTextSize(1);
  oled.setCursor(0, 24);  oled.print(alarmType == "help" ? "Help was requested" : "Unknown person seen");
  oled.setCursor(0, 36);  if (alarmWhy.length()) oled.print(alarmWhy);
  oled.setCursor(0, 48);  oled.print("for "); oled.print((millis() - alarmSince) / 1000); oled.print("s  PC: disarm");
  oled.display();
}

// Page 2: what is working and what is not.
void drawHealthPage() {
  oled.setTextSize(1);
  oled.setCursor(0, 0);   oled.print("SYSTEM CHECK");
  oled.setCursor(0, 10);  oled.print("WiFi:"); oled.print(okStr(WiFi.status() == WL_CONNECTED));
                          oled.print(" "); oled.print(WiFi.RSSI()); oled.print("dBm");
  oled.setCursor(0, 20);  oled.print("Mic:"); oled.print(okStr(micOk)); oled.print(" Spk:"); oled.print(okStr(spkOk));
  oled.setCursor(0, 30);  oled.print("GPS:");
  if (gps.charsProcessed() < 10) oled.print("no wire");
  else if (gps.location.isValid() && gps.location.age() < 10000) oled.print("fix");
  else oled.print("no fix");
  oled.print(" LED8:"); oled.print(okStr(pcfOk));
  oled.setCursor(0, 40);  oled.print("PC:"); oled.print(laptopOnline ? "on" : "OFF");
                          oled.print(" Cam:"); oled.print(sysCam);
  oled.setCursor(0, 50);  oled.print("Voice:"); oled.print(sysVoice);
  oled.display();
}

void drawOled() {
  if (!oledOk) return;
  oled.clearDisplay();
  oled.setTextColor(OLED_WHITE);
  if (alarmOn) { drawAlarmScreen(); return; }
  if (millis() >= msgUntil && (state == IDLE || state == LISTENING) && (millis() / 4000) % 2 == 1) {
    drawHealthPage();
    return;
  }
  if (millis() < msgUntil) {
    if (oledMsg.length() <= 30) { oled.setTextSize(2); oled.setCursor(0, 8); }   // short = big letters
    else { oled.setTextSize(1); oled.setCursor(0, 0); }                          // long = small letters, wraps
    oled.print(oledMsg);
    oled.display();
    return;
  }
  oled.setTextSize(1);
  oled.setCursor(0, 0);  oled.print("SRIJANA  "); oled.print(STATE_NAME[state]);
  if (state == THINKING) { static const char sp[] = "|/-\\"; oled.print(" "); oled.print(sp[(millis() / 150) % 4]); }   // spinner = processing
  oled.setCursor(0, 10);
  if (WiFi.status() == WL_CONNECTED) oled.print(WiFi.localIP()); else oled.print("Wi-Fi: connecting");
  oled.setCursor(0, 20);
  oled.print("L:");
  for (int i = 0; i < NLIGHTS; i++) oled.print(lightState[i] ? 1 : 0);
  oled.print(" F:"); oled.print(fanSpeed);
  oled.setCursor(0, 30);
  if (gps.location.isValid() && gps.location.age() < 10000) {
    oled.print(gps.location.lat(), 4); oled.print(","); oled.print(gps.location.lng(), 4);
  } else {
    oled.print("GPS: no fix  sat:"); oled.print(gps.satellites.isValid() ? gps.satellites.value() : 0);
  }
  oled.setCursor(0, 40);
  if (state == THINKING && sysAi.length()) { oled.print("Working: "); oled.print(sysAi); }
  else { oled.print("PC:"); oled.print(laptopOnline ? "online" : "offline"); oled.print(" M:"); oled.print(motorSpeed); }
  oled.drawRect(0, 52, 128, 10, OLED_WHITE);
  oled.fillRect(2, 54, map(micLevel, 0, 100, 0, 124), 6, OLED_WHITE);
  oled.display();
}

// ================= PRESENCE SENSOR =================
// Switches the lights in PRESENCE_MASK on when the sensor detects someone, and off again after
// PRESENCE_OFF_AFTER ms without detection. Only lights that the sensor itself switched on are switched off.
bool presenceActive = false;
uint8_t presenceOnBits = 0;
unsigned long presenceLast = 0;

void presenceTick() {
  if (!USE_PRESENCE) return;
  if (alarmOn) { presenceActive = false; presenceOnBits = 0; return; }   // the alarm is in charge
  bool detected = digitalRead(PRESENCE_PIN) == (PRESENCE_ACTIVE_HIGH ? HIGH : LOW);
  unsigned long now = millis();
  if (detected) {
    presenceLast = now;
    if (!presenceActive) {
      presenceActive = true;
      presenceOnBits = 0;
      for (int i = 0; i < NLIGHTS; i++) {
        if ((PRESENCE_MASK & (1 << i)) && !lightState[i]) {
          setLightN(i, true);
          presenceOnBits |= (1 << i);
        }
      }
    }
  } else if (presenceActive && now - presenceLast > PRESENCE_OFF_AFTER) {
    for (int i = 0; i < NLIGHTS; i++) {
      if ((presenceOnBits & (1 << i)) && lightState[i]) setLightN(i, false);
    }
    presenceActive = false;
    presenceOnBits = 0;
  }
}

// ================= SETUP HELPERS =================
bool startMic() {
  i2s_config_t c = {};
  c.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX);
  c.sample_rate = RATE;
  c.bits_per_sample = I2S_BITS_PER_SAMPLE_32BIT;
  c.channel_format = I2S_CHANNEL_FMT_ONLY_LEFT;
  c.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  c.intr_alloc_flags = ESP_INTR_FLAG_LEVEL1;
  c.dma_buf_count = 8;
  c.dma_buf_len = 256;
  if (i2s_driver_install(MIC_PORT, &c, 0, NULL) != ESP_OK) return false;
  i2s_pin_config_t p = {};
  p.mck_io_num = I2S_PIN_NO_CHANGE;
  p.bck_io_num = MIC_SCK; p.ws_io_num = MIC_WS;
  p.data_out_num = I2S_PIN_NO_CHANGE; p.data_in_num = MIC_SD;
  return i2s_set_pin(MIC_PORT, &p) == ESP_OK;
}

bool startSpeaker() {
  i2s_config_t c = {};
  c.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_TX);
  c.sample_rate = RATE;
  c.bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT;
  c.channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT;
  c.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  c.intr_alloc_flags = ESP_INTR_FLAG_LEVEL1;
  c.dma_buf_count = 8;
  c.dma_buf_len = 256;
  c.tx_desc_auto_clear = true;
  if (i2s_driver_install(SPK_PORT, &c, 0, NULL) != ESP_OK) return false;
  i2s_pin_config_t p = {};
  p.mck_io_num = I2S_PIN_NO_CHANGE;
  p.bck_io_num = SPK_BCLK; p.ws_io_num = SPK_LRC;
  p.data_out_num = SPK_DIN; p.data_in_num = I2S_PIN_NO_CHANGE;
  return i2s_set_pin(SPK_PORT, &p) == ESP_OK;
}

void bootText(const char* line) {
  Serial.println(line);
  if (!oledOk) return;
  oled.clearDisplay(); oled.setTextSize(1); oled.setTextColor(OLED_WHITE);
  oled.setCursor(0, 0); oled.println("SRIJANA"); oled.println(); oled.println(line);
  oled.display();
}

void addNetworks() {
  if (WIFI1_SSID[0]) wifiMulti.addAP(WIFI1_SSID, WIFI1_PASS);
  if (WIFI2_SSID[0]) wifiMulti.addAP(WIFI2_SSID, WIFI2_PASS);
}

// ================= SETUP / LOOP =================
void setup() {
  Serial.begin(115200);
  Serial.printf("\nReset reason: %d  (1 = power on, 3 = software, 15 = BROWNOUT = weak power)\n", (int)esp_reset_reason());
  spkLock = xSemaphoreCreateMutex();
  const uint8_t outs[] = {LIGHT_PIN, BEDROOM_PIN, KITCHEN_PIN, LISTENING_PIN, THINKING_PIN, SPEAKING_PIN, BEEPER_PIN};
  for (uint8_t p : outs) { pinMode(p, OUTPUT); digitalWrite(p, LOW); }
  pinMode(FAN_PIN, OUTPUT);
  pinMode(MOTOR_PIN, OUTPUT);
  if (USE_PRESENCE) pinMode(PRESENCE_PIN, INPUT);
  PWM_ATTACH(FAN_PIN, 0);
  PWM_ATTACH(MOTOR_PIN, 1);
  setFan(0);
  setMotor(0);

  Wire.begin(OLED_SDA, OLED_SCL);
  Wire.setClock(400000);
  oledOk = OLED_BEGIN();
  bootText("Starting...");

  Wire.beginTransmission(PCF_ADDR);
  pcfOk = (Wire.endTransmission() == 0);
  pcfBits = 0xFF;
  pcfWrite();
  Serial.printf("LED expander PCF8574 at 0x%02X: %s\n", PCF_ADDR,
                pcfOk ? "ok" : "NOT FOUND (hall/porch/garden/desk LEDs will not work)");

  const uint8_t groups[] = {LIGHT_PIN, BEDROOM_PIN, KITCHEN_PIN, LISTENING_PIN, THINKING_PIN, SPEAKING_PIN};
  for (uint8_t p : groups) { digitalWrite(p, HIGH); delay(200); digitalWrite(p, LOW); }
  for (int i = 3; i < NLIGHTS; i++) { setLightN(i, true); delay(200); setLightN(i, false); }
  beep(1, 80);

  gpsSerial.setRxBufferSize(1024);
  gpsSerial.begin(9600, SERIAL_8N1, GPS_RX, GPS_TX);
  micOk = startMic();
  spkOk = startSpeaker();
  Serial.printf("Mic: %s  Speaker: %s  OLED: %s\n", micOk ? "ok" : "FAIL", spkOk ? "ok" : "FAIL", oledOk ? "ok" : "FAIL");
  if (spkOk) { playTone(660, 80); playTone(880, 80); }

#if USE_BT
  BT.begin("Srijana-ESP32");
  Serial.println("Bluetooth started: Srijana-ESP32");
#endif

  WiFi.persistent(false);
  WiFi.setHostname("srijana");
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
#if !USE_BT
  WiFi.setSleep(false);              // smoother live audio
#endif
  addNetworks();
  bootText("Connecting Wi-Fi...");
  unsigned long t0 = millis();
  while (wifiMulti.run(6000) != WL_CONNECTED && millis() - t0 < 25000) {
    Serial.print(".");
    handleBluetooth();
  }
  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("\nConnected! IP address: "); Serial.println(WiFi.localIP());
  } else {
    Serial.println("\nWi-Fi not connected yet - will keep trying in the background.");
  }
  setupRoutes();
  micServer.begin();
  spkServer.begin();
  xTaskCreatePinnedToCore(micTask, "mic", 4096, NULL, 2, NULL, 0);
  xTaskCreatePinnedToCore(spkTask, "spk", 4096, NULL, 2, NULL, 0);
  Serial.println("Server started");
}

void loop() {
  server.handleClient();
  handleBluetooth();
  while (gpsSerial.available()) gps.encode(gpsSerial.read());

  if (WiFi.status() != WL_CONNECTED) {
    mdnsOn = false;
    if (millis() - lastWifiTry > 8000) { lastWifiTry = millis(); Serial.println("Wi-Fi lost - searching..."); wifiMulti.run(5000); }
  } else if (!mdnsOn) {
    MDNS.end();
    mdnsOn = MDNS.begin("srijana");
    if (mdnsOn) MDNS.addService("http", "tcp", 80);
    Serial.print("Wi-Fi OK. IP address: "); Serial.println(WiFi.localIP());
  }

  // If the laptop program stops pinging, the status LEDs go off. Lights and fan stay as they are.
  bool online = lastPing != 0 && millis() - lastPing < PING_TIMEOUT;
  if (laptopOnline && !online) setState(IDLE);
  laptopOnline = online;

  alarmTick();                                   // security beeper (does nothing unless an alarm is on)
  presenceTick();                                // optional PIR / IR sensor (does nothing unless USE_PRESENCE is true)
  if (millis() - lastDraw > (alarmOn ? 120 : 300)) { lastDraw = millis(); drawOled(); }
  delay(1);
}

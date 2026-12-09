#include <MatrixMiniR4.h>
#include <EEPROM.h>

const uint8_t LEFT_MOTOR  = 1;
const uint8_t RIGHT_MOTOR = 2;
const bool LEFT_REVERSE   = false;
const bool RIGHT_REVERSE  = true;
const bool REVERSE_STEER  = false;

const long MV_BAUD = 115200;
const unsigned long MV_STALE_MS = 300;
const int IMG_W = 320, IMG_H = 240;

int SEARCH_SPEED = 25;
int SEEN_FRAMES = 3;

int   APPROACH_FAST = 45;
int   APPROACH_SLOW = 25;
float KP_STEER = 0.18;
int   MAX_STEER = 30;
const unsigned long LOST_MS = 800;

int GRAB_W = 150;
int GRAB_BOTTOM_Y = 215;
int GRAB_ALIGN_PX = 40;

int      FINAL_SPEED = 25;
int      FINAL_PUSH_DEG = 120;
const unsigned long FINAL_TIMEOUT_MS = 2000;
int      BACKOFF_DEG = 360;

int GRIP_OPEN  = 90;
int GRIP_CLOSE = 20;
const unsigned long GRIP_MS = 600;

const unsigned long BTN_POLL_MS = 50;

enum State { WAIT_START, SEARCH, APPROACH, FINAL_PUSH, GRAB, HOLD };

const uint8_t MV_MAX = 20;
uint16_t mvRaw[MV_MAX];
uint8_t  mvLen = 0;
unsigned long mvLastMs = 0;
unsigned long mvGood = 0, mvBad = 0;

struct Target {
  bool found;
  int x, y, w, h;
  uint16_t pixels, frame;
} mv;

bool mvPoll() {
  static uint8_t state = 0, len = 0, idx = 0, chk = 0;
  static uint8_t buf[MV_MAX * 2];
  bool got = false;

  while (Serial1.available()) {
    uint8_t b = Serial1.read();
    switch (state) {
      case 0:
        if (b == 0xAA) { chk = 0xAA; state = 1; }
        break;
      case 1:
        if (b == 0 || b > MV_MAX) { state = 0; break; }
        len = b; chk ^= b; idx = 0; state = 2;
        break;
      case 2:
        buf[idx++] = b; chk ^= b;
        if (idx >= len * 2) state = 3;
        break;
      case 3:
        if (b == chk) {
          for (uint8_t i = 0; i < len; i++) mvRaw[i] = buf[2 * i] | ((uint16_t)buf[2 * i + 1] << 8);
          mvLen = len;
          mvLastMs = millis();
          mvGood++;
          got = true;
        } else {
          mvBad++;
        }
        state = 0;
        break;
    }
  }
  return got;
}

void mvDecode() {
  if (mvLen < 7) return;
  mv.found = mvRaw[0] & 0x01;
  mv.x = mvRaw[1]; mv.y = mvRaw[2]; mv.w = mvRaw[3]; mv.h = mvRaw[4];
  mv.pixels = mvRaw[5];
  mv.frame = mvRaw[6];
}

bool mvFresh() { return mvLastMs != 0 && millis() - mvLastMs < MV_STALE_MS; }
bool seeTarget() { return mvFresh() && mv.found; }

int blobBottom() { return mv.y + mv.h / 2; }
bool isArrived() { return (mv.w >= GRAB_W) || (blobBottom() >= GRAB_BOTTOM_Y); }
int steerErr() { int e = mv.x - IMG_W / 2; return REVERSE_STEER ? -e : e; }

const unsigned long DRIVE_PERIOD_MS = 30;
int lastL = 9999, lastR = 9999;
unsigned long lastDriveMs = 0;

void driveMove(int l, int r, bool force = false) {
  l = constrain(l, -100, 100); r = constrain(r, -100, 100);
  unsigned long now = millis();
  if (!force) {
    if (l == lastL && r == lastR) return;
    if (now - lastDriveMs < DRIVE_PERIOD_MS) return;
  }
  lastDriveMs = now; lastL = l; lastR = r;
  MiniR4.DriveDC.Move(l, r);
}
void stopMotors() {
  if (lastL == 0 && lastR == 0) return;
  lastL = lastR = 0; lastDriveMs = millis();
  MiniR4.DriveDC.Move(0, 0);
  MiniR4.DriveDC.brake(true);
}
bool gripClosed = false;
void gripper(bool closed) { gripClosed = closed; MiniR4.RC3.setAngle((uint16_t)constrain(closed ? GRIP_CLOSE : GRIP_OPEN, 0, 180)); }

int32_t driveDegAbs() { int32_t d = MiniR4.DriveDC.getDegrees(); return d < 0 ? -d : d; }

const char* const STATE_NAME[] = { "WAIT", "SEARCH", "APPROACH", "FINAL", "GRAB", "HOLD" };
State state = WAIT_START;
unsigned long stateMs = 0;
unsigned long lastSeenMs = 0;
uint8_t seenCount = 0;
int searchDir = 1;

void showState() {
  Serial.print(F("狀態 → ")); Serial.println(STATE_NAME[state]);
  MiniR4.OLED.clearDisplay();
  MiniR4.OLED.setTextSize(2);
  MiniR4.OLED.setCursor(0, 0);
  MiniR4.OLED.print(STATE_NAME[state]);
  MiniR4.OLED.display();
}

void enter(State s) {
  state = s;
  stateMs = millis();
  switch (s) {
    case WAIT_START: stopMotors(); gripper(false); MiniR4.LED.setColor(1, 0, 0, 255); break;
    case SEARCH:     seenCount = 0; gripper(false); MiniR4.LED.setColor(1, 255, 255, 0); break;
    case APPROACH:   lastSeenMs = millis(); MiniR4.LED.setColor(1, 0, 255, 0); break;
    case FINAL_PUSH:
      MiniR4.DriveDC.resetCounter();
      Serial.print(F("[前推開始] deg=")); Serial.println(MiniR4.DriveDC.getDegrees());
      if (FINAL_PUSH_DEG > 0) driveMove(FINAL_SPEED, FINAL_SPEED, true);
      break;
    case GRAB:       stopMotors(); gripper(true); MiniR4.LED.setColor(1, 255, 0, 0); break;
    case HOLD:       stopMotors(); MiniR4.Buzzer.Tone(880, 150); break;
  }
  showState();
}

void tick(bool newPacket) {
  unsigned long now = millis();
  switch (state) {
    case WAIT_START:
    case HOLD:
      break;

    case SEARCH:
      driveMove(searchDir * SEARCH_SPEED, -searchDir * SEARCH_SPEED);
      if (newPacket) seenCount = mv.found ? seenCount + 1 : 0;
      if (!mvFresh()) seenCount = 0;
      if (seenCount >= SEEN_FRAMES) enter(APPROACH);
      break;

    case APPROACH: {
      if (!seeTarget()) {
        stopMotors();
        if (now - lastSeenMs > LOST_MS) enter(SEARCH);
        break;
      }
      lastSeenMs = now;
      int err = steerErr();
      searchDir = (err >= 0) ? 1 : -1;

      bool arrived = isArrived();
      if (arrived && abs(err) <= GRAB_ALIGN_PX) {
        Serial.print(F("[到位] w=")); Serial.print(mv.w); Serial.print(F(" y=")); Serial.print(mv.y);
        Serial.print(F(" h=")); Serial.print(mv.h); Serial.print(F(" 下緣=")); Serial.print(blobBottom());
        Serial.print(F(" err=")); Serial.print(err); Serial.print(F(" 進接近後ms=")); Serial.println(now - stateMs);
        enter(FINAL_PUSH); break;
      }

      int steer = constrain((int)(KP_STEER * err), -MAX_STEER, MAX_STEER);
      int fwd;
      if (arrived) fwd = 0;
      else fwd = map(constrain(mv.w, 0, GRAB_W), 0, GRAB_W, APPROACH_FAST, APPROACH_SLOW);
      if (fwd == 0 && steer != 0 && abs(steer) < SEARCH_SPEED)
        steer = (steer > 0) ? SEARCH_SPEED : -SEARCH_SPEED;
      driveMove(fwd + steer, fwd - steer);
      break;
    }

    case FINAL_PUSH: {
      static unsigned long lastEnc = 0;
      bool done = (FINAL_PUSH_DEG <= 0) || (now - stateMs > FINAL_TIMEOUT_MS);
      if (!done && now - lastEnc >= 20) {
        lastEnc = now;
        done = driveDegAbs() >= FINAL_PUSH_DEG;
      }
      if (done) {
        Serial.print(F("[前推結束] ms=")); Serial.print(now - stateMs);
        Serial.print(F(" deg=")); Serial.println(MiniR4.DriveDC.getDegrees());
        enter(GRAB);
      }
      break;
    }

    case GRAB:
      if (now - stateMs > GRIP_MS) enter(HOLD);
      break;
  }
}

void releaseAndBackOff() {
  gripper(false); delay(GRIP_MS);
  MiniR4.DriveDC.resetCounter();
  driveMove(-FINAL_SPEED, -FINAL_SPEED, true);
  unsigned long t0 = millis();
  while (driveDegAbs() < BACKOFF_DEG && millis() - t0 < 1500) { mvPoll(); delay(20); }
  stopMotors();
  mvLastMs = 0; mv.found = false;
  searchDir = -searchDir;
  enter(SEARCH);
}

struct Param { const char* name; int* i; float* f; };
Param PARAMS[] = {
  {"GRAB_W", &GRAB_W, nullptr}, {"GRAB_BOTTOM_Y", &GRAB_BOTTOM_Y, nullptr},
  {"GRAB_ALIGN_PX", &GRAB_ALIGN_PX, nullptr}, {"FINAL_PUSH_DEG", &FINAL_PUSH_DEG, nullptr},
  {"FINAL_SPEED", &FINAL_SPEED, nullptr}, {"BACKOFF_DEG", &BACKOFF_DEG, nullptr},
  {"GRIP_OPEN", &GRIP_OPEN, nullptr}, {"GRIP_CLOSE", &GRIP_CLOSE, nullptr},
  {"SEARCH_SPEED", &SEARCH_SPEED, nullptr}, {"SEEN_FRAMES", &SEEN_FRAMES, nullptr},
  {"APPROACH_FAST", &APPROACH_FAST, nullptr}, {"APPROACH_SLOW", &APPROACH_SLOW, nullptr},
  {"KP_STEER", nullptr, &KP_STEER}, {"MAX_STEER", &MAX_STEER, nullptr},
};
const uint8_t N_PARAMS = sizeof(PARAMS) / sizeof(PARAMS[0]);

const uint32_t CFG_MAGIC = 0x52474200UL | N_PARAMS;
void saveParams() {
  int a = 0;
  EEPROM.put(a, CFG_MAGIC); a += 4;
  for (uint8_t k = 0; k < N_PARAMS; k++, a += 4) {
    if (PARAMS[k].f) EEPROM.put(a, *PARAMS[k].f); else EEPROM.put(a, (int32_t)*PARAMS[k].i);
  }
}
bool loadParams() {
  uint32_t m = 0; EEPROM.get(0, m);
  if (m != CFG_MAGIC) return false;
  int a = 4;
  for (uint8_t k = 0; k < N_PARAMS; k++, a += 4) {
    if (PARAMS[k].f) EEPROM.get(a, *PARAMS[k].f);
    else { int32_t v; EEPROM.get(a, v); *PARAMS[k].i = v; }
  }
  return true;
}

#define FW_VER "1.1.0"
void printParams() {
  Serial.println(F("#V," FW_VER));
  Serial.print(F("#P"));
  for (uint8_t k = 0; k < N_PARAMS; k++) {
    Serial.print(','); Serial.print(PARAMS[k].name); Serial.print('=');
    if (PARAMS[k].f) Serial.print(*PARAMS[k].f, 3); else Serial.print(*PARAMS[k].i);
  }
  Serial.println();
}

void handleCommand(char* cmd) {
  if (strncmp(cmd, "SET ", 4) == 0) {
    char* name = cmd + 4;
    char* val = strchr(name, ' ');
    if (!val) return;
    *val++ = 0;
    for (uint8_t k = 0; k < N_PARAMS; k++) {
      if (strcmp(name, PARAMS[k].name) == 0) {
        if (PARAMS[k].f) *PARAMS[k].f = atof(val); else *PARAMS[k].i = atoi(val);
        if (state == WAIT_START || state == SEARCH) {
          if (strncmp(name, "GRIP_", 5) == 0) gripper(gripClosed);
        }
        break;
      }
    }
    printParams();
  } else if (strcmp(cmd, "GET") == 0) printParams();
  else if (strcmp(cmd, "START") == 0) { if (state == WAIT_START) enter(SEARCH); }
  else if (strcmp(cmd, "STOP") == 0) enter(WAIT_START);
  else if (strcmp(cmd, "GRIP 1") == 0) gripper(true);
  else if (strcmp(cmd, "GRIP 0") == 0) gripper(false);
  else if (strcmp(cmd, "RELEASE") == 0) { if (state == HOLD) releaseAndBackOff(); }
  else if (strcmp(cmd, "SAVE") == 0) { saveParams(); Serial.println(F("#S,OK")); }
  else if (strcmp(cmd, "FACTORY") == 0) { EEPROM.put(0, (uint32_t)0); Serial.println(F("#S,FACTORY")); }
}

void serviceCommands() {
  static char buf[48];
  static uint8_t n = 0;
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\r') continue;
    if (c == '\n') { buf[n] = 0; if (n) handleCommand(buf); n = 0; }
    else if (n < sizeof(buf) - 1) buf[n++] = c;
  }
}

void sendTelemetry() {
  Serial.print(F("#T,")); Serial.print(STATE_NAME[state]);
  Serial.print(','); Serial.print(mvFresh());
  Serial.print(','); Serial.print(mv.found);
  Serial.print(','); Serial.print(mv.x); Serial.print(','); Serial.print(mv.y);
  Serial.print(','); Serial.print(mv.w); Serial.print(','); Serial.print(mv.h);
  Serial.print(','); Serial.print(blobBottom());
  Serial.print(','); Serial.print(steerErr());
  Serial.print(','); Serial.print(mv.found && isArrived());
  Serial.print(','); Serial.print(mvGood); Serial.print(','); Serial.println(mvBad);
}

void serviceButtons() {
  static unsigned long lastPoll = 0;
  static bool upWas = false, downWas = false;
  if (millis() - lastPoll < BTN_POLL_MS) return;
  lastPoll = millis();

  bool up = MiniR4.BTN_UP.getState();
  bool down = MiniR4.BTN_DOWN.getState();
  if (down && !downWas) enter(state == WAIT_START ? SEARCH : WAIT_START);
  if (up && !upWas && state == HOLD) releaseAndBackOff();
  upWas = up; downWas = down;
}

void setup() {
  MiniR4.begin();
  MiniR4.PWR.setBattCell(2);
  Serial.begin(115200);
  Serial1.begin(MV_BAUD);

  MiniR4.DriveDC.begin(LEFT_MOTOR, RIGHT_MOTOR, LEFT_REVERSE, RIGHT_REVERSE);
  Serial.println(loadParams() ? F("已載入儲存的參數") : F("使用程式預設參數"));
  enter(WAIT_START);
  Serial.println(F("按下鍵開始"));
  printParams();
}

void loop() {
  bool newPacket = mvPoll();
  if (newPacket) mvDecode();

  serviceButtons();
  tick(newPacket);

  serviceCommands();
  static unsigned long lastTel = 0;
  if (millis() - lastTel >= 100) { lastTel = millis(); sendTelemetry(); }
}

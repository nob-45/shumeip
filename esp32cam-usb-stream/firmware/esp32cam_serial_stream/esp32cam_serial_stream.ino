/*
 * esp32cam_serial_stream.ino
 * ---------------------------------------------------------------------------
 * Streams JPEG frames from an AI-Thinker ESP32-CAM over the USB-UART bridge.
 *
 *   Board  : AI Thinker ESP32-CAM   (FQBN esp32:esp32:esp32cam)
 *   Sensor : OV3660 (auto-detected from the SCCB PID; OV2640 also works)
 *   Link   : UART0 (GPIO1=TX / GPIO3=RX) -> CH340 adapter -> /dev/ttyUSB0
 *   Wi-Fi  : NOT used at all. Serial only.
 *
 * Wire protocol (all integers little-endian):
 *     byte 0    0xAA          magic
 *     byte 1    0x55          magic
 *     byte 2..5 uint32 length of the JPEG payload
 *     byte 6..   JPEG payload (starts 0xFF 0xD8, ends 0xFF 0xD9)
 *
 * Host -> board commands (a single ASCII byte, newline is ignored):
 *     'C'  capture and send exactly one frame
 *     'S'  start continuous streaming
 *     'T'  stop continuous streaming
 *     'I'  print the human-readable info banner
 *     'F'  cycle through the frame sizes without re-opening the camera
 *
 * The banner is emitted once per second while idle so that the Pi-side
 * reader can identify the device no matter when it attaches.
 * ---------------------------------------------------------------------------
 */
#include "esp_camera.h"
#include <Arduino.h>

/* ------------------------- AI-Thinker ESP32-CAM pins -------------------- */
#define PWDN_GPIO_NUM   32
#define RESET_GPIO_NUM  -1
#define XCLK_GPIO_NUM    0
#define SIOD_GPIO_NUM   26   /* SCCB SDA */
#define SIOC_GPIO_NUM   27   /* SCCB SCL */
#define Y9_GPIO_NUM     35
#define Y8_GPIO_NUM     34
#define Y7_GPIO_NUM     39
#define Y6_GPIO_NUM     36
#define Y5_GPIO_NUM     21
#define Y4_GPIO_NUM     19
#define Y3_GPIO_NUM     18
#define Y2_GPIO_NUM      5
#define VSYNC_GPIO_NUM  25
#define HREF_GPIO_NUM   23
#define PCLK_GPIO_NUM   22

#define STREAM_BAUD      921600
#define MAGIC0           0xAA
#define MAGIC1           0x55
#define DEFAULT_QUALITY  12

/* Frame sizes offered by the 'F' command, biggest first, then smallest. */
static const framesize_t SIZES[] = {
  FRAMESIZE_QVGA,   /* 320x240  - best latency over 921600 baud */
  FRAMESIZE_HVGA,   /* 480x320 */
  FRAMESIZE_VGA,    /* 640x480 */
  FRAMESIZE_CIF,    /* 400x296 */
  FRAMESIZE_QQVGA,  /* 160x120 */
};
static const char *SIZE_NAMES[] = {"QVGA 320x240", "HVGA 480x320",
                                   "VGA 640x480", "CIF 400x296",
                                   "QQVGA 160x120"};
#define NSIZES ((int)(sizeof(SIZES) / sizeof(SIZES[0])))

static bool       streaming   = false;
static bool       camOk       = false;
static uint8_t    sizeIdx     = 0;
static uint32_t   frameCount  = 0;
static uint32_t   idleMs      = 0;

/* ------------------------------- helpers -------------------------------- */
static camera_config_t makeConfig(int xclk) {
  camera_config_t c;
  memset(&c, 0, sizeof(c));
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer   = LEDC_TIMER_0;
  c.pin_d0       = Y2_GPIO_NUM;
  c.pin_d1       = Y3_GPIO_NUM;
  c.pin_d2       = Y4_GPIO_NUM;
  c.pin_d3       = Y5_GPIO_NUM;
  c.pin_d4       = Y6_GPIO_NUM;
  c.pin_d5       = Y7_GPIO_NUM;
  c.pin_d6       = Y8_GPIO_NUM;
  c.pin_d7       = Y9_GPIO_NUM;
  c.pin_xclk     = XCLK_GPIO_NUM;
  c.pin_pclk     = PCLK_GPIO_NUM;
  c.pin_vsync    = VSYNC_GPIO_NUM;
  c.pin_href     = HREF_GPIO_NUM;
  c.pin_sccb_sda = SIOD_GPIO_NUM;
  c.pin_sccb_scl = SIOC_GPIO_NUM;
  c.pin_pwdn     = PWDN_GPIO_NUM;
  c.pin_reset    = RESET_GPIO_NUM;
  c.xclk_freq_hz = xclk;
  c.pixel_format = PIXFORMAT_JPEG;
  c.frame_size   = SIZES[sizeIdx];
  c.jpeg_quality = DEFAULT_QUALITY;
  c.fb_count     = psramFound() ? 2 : 1;
  c.fb_location  = psramFound() ? CAMERA_FB_IN_PSRAM : CAMERA_FB_IN_DRAM;
  c.grab_mode    = CAMERA_GRAB_LATEST;
  return c;
}

static void printBanner() {
  Serial.printf(
      "\nESP32CAM_READY fw=1.0 mac=%04X%08X psram=%s heap=%u size=%s\n",
      (uint16_t)(ESP.getEfuseMac() >> 32), (uint32_t)ESP.getEfuseMac(),
      psramFound() ? "yes" : "no", (unsigned)ESP.getFreeHeap(),
      SIZE_NAMES[sizeIdx]);
}

/*
 * OV3660 boards are picky about the master clock, and a marginal ribbon
 * cable makes the SCCB probe fail. Try the known-good clocks in turn.
 */
static bool initCamera() {
  const int xclkTry[] = {20000000, 10000000, 24000000};
  for (size_t i = 0; i < sizeof(xclkTry) / sizeof(xclkTry[0]); i++) {
    camera_config_t cfg = makeConfig(xclkTry[i]);
    esp_err_t err = esp_camera_init(&cfg);
    if (err == ESP_OK) {
      sensor_t *s = esp_camera_sensor_get();
      if (s) {
        s->set_framesize(s, SIZES[sizeIdx]);
        s->set_quality(s, DEFAULT_QUALITY);
        const char *who = (s->id.PID == 0x3660) ? "OV3660"
                        : (s->id.PID == 0x26)   ? "OV2640"
                                                : "UNKNOWN";
        Serial.printf("CAM_OK xclk=%d sensor=%s pid=0x%04X\n",
                      xclkTry[i], who, s->id.PID);
      } else {
        Serial.printf("CAM_OK xclk=%d (no sensor handle)\n", xclkTry[i]);
      }
      return true;
    }
    Serial.printf("CAM_FAIL xclk=%d err=0x%X\n", xclkTry[i], err);
    delay(200);
  }
  Serial.println("CAM_FAIL all clocks exhausted - check the camera ribbon "
                 "cable / 5V supply, then reset the board.");
  return false;
}

static bool sendFrame() {
  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) {
    return false;
  }
  uint32_t n = fb->len;
  uint8_t hdr[6];
  hdr[0] = MAGIC0;
  hdr[1] = MAGIC1;
  hdr[2] = (uint8_t)(n & 0xFF);
  hdr[3] = (uint8_t)((n >> 8) & 0xFF);
  hdr[4] = (uint8_t)((n >> 16) & 0xFF);
  hdr[5] = (uint8_t)((n >> 24) & 0xFF);
  Serial.write(hdr, sizeof(hdr));
  Serial.write(fb->buf, n);
  esp_camera_fb_return(fb);
  frameCount++;
  return true;
}

static void applySize() {
  sensor_t *s = esp_camera_sensor_get();
  if (s) {
    s->set_framesize(s, SIZES[sizeIdx]);
  }
  Serial.printf("SIZE=%s\n", SIZE_NAMES[sizeIdx]);
}

static void handleCommand(int ch) {
  switch (ch) {
    case 'C':
      streaming = false;
      if (camOk) {
        sendFrame();
      }
      break;
    case 'S':
      streaming = true;
      break;
    case 'T':
      streaming = false;
      break;
    case 'F':
      sizeIdx = (uint8_t)((sizeIdx + 1) % NSIZES);
      applySize();
      break;
    case 'I':
      printBanner();
      break;
    case 'R':  /* soft restart of the camera driver, useful after a glitch */
      streaming = false;
      esp_camera_deinit();
      camOk = false;
      delay(100);
      camOk = initCamera();
      break;
    default:
      break;  /* ignore CR/LF and anything else */
  }
}

/* ------------------------------- setup ---------------------------------- */
void setup() {
  Serial.begin(STREAM_BAUD);
  delay(400);                 /* let the CH340 settle after the reset */
  for (int i = 0; i < 10; i++) {   /* flush the boot noise */
    while (Serial.available()) {
      Serial.read();
    }
    delay(5);
  }

  camOk = initCamera();
  printBanner();
  if (camOk) {
    streaming = true;         /* auto-start so the Pi sees a picture at once */
  }
}

/* -------------------------------- loop ---------------------------------- */
void loop() {
  while (Serial.available()) {
    handleCommand(Serial.read());
  }

  if (streaming && camOk) {
    if (!sendFrame()) {
      delay(5);
    }
    return;
  }

  /* Idle: re-emit the banner about once a second, and keep trying to bring a
     camera that failed at boot back to life (loose ribbon cables recover). */
  if (millis() - idleMs >= 1000) {
    idleMs = millis();
    if (!camOk) {
      camOk = initCamera();
      if (camOk) {
        streaming = true;
      }
    }
    if (!streaming) {
      printBanner();
    }
  }
  delay(2);
}

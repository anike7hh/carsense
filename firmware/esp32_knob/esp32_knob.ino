/*
  CarSense - ESP32 "fault knob" node (zero-cost rig)
  ----------------------------------------------------
  Reads physical props and streams them over USB serial to the laptop, where
  pitwall/bridge_esp32.py turns them into vehicle signals on the CAN bus.

    Potentiometer (10k)  -> GPIO34  : rear-left tyre pressure (turn down = puncture)
    Temperature sensor   -> GPIO4   : DS18B20 data (4.7k pull-up to 3.3V)   [or LM35 on GPIO35]
    Push button          -> GPIO15  : ADAS disengage (to GND, internal pull-up)
    12V PC fan tach wire -> GPIO27  : coolant pump rpm (optional, 10k pull-up to 3.3V)

  Output line, 5 times a second:
    PW,tyre=29.5,temp=31.25,rpm=1200,adas=3

  Libraries (Arduino Library Manager): OneWire, DallasTemperature
*/
#define USE_DS18B20 1       // set to 0 to use an LM35 on GPIO35 instead
#define POT_PIN   34
#define LM35_PIN  35
#define BTN_PIN   15
#define TACH_PIN  27
#define ONEWIRE_PIN 4

#if USE_DS18B20
#include <OneWire.h>
#include <DallasTemperature.h>
OneWire oneWire(ONEWIRE_PIN);
DallasTemperature ds(&oneWire);
#endif

volatile unsigned long tachPulses = 0;
void IRAM_ATTR onTach() { tachPulses++; }

unsigned long adasCount = 0;
bool lastBtn = HIGH;
unsigned long lastSend = 0, lastTach = 0;
float rpm = -1;

void setup() {
  Serial.begin(115200);
  pinMode(BTN_PIN, INPUT_PULLUP);
  pinMode(TACH_PIN, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(TACH_PIN), onTach, FALLING);
  analogReadResolution(12);
#if USE_DS18B20
  ds.begin();
  ds.setWaitForConversion(false);
  ds.requestTemperatures();
#endif
}

float readTemp() {
#if USE_DS18B20
  float t = ds.getTempCByIndex(0);
  ds.requestTemperatures();
  return (t < -100) ? NAN : t;
#else
  return analogReadMilliVolts(LM35_PIN) / 10.0;   // LM35: 10 mV per degC
#endif
}

void loop() {
  bool b = digitalRead(BTN_PIN);
  if (lastBtn == HIGH && b == LOW) { adasCount++; delay(30); }   // simple debounce
  lastBtn = b;

  unsigned long now = millis();
  if (now - lastTach >= 1000) {                 // PC fans give 2 pulses per revolution
    noInterrupts(); unsigned long p = tachPulses; tachPulses = 0; interrupts();
    rpm = (p > 0) ? p * 30.0 : -1;              // -1 = no fan connected
    lastTach = now;
  }
  if (now - lastSend >= 200) {
    float tyre = 20.0 + (analogRead(POT_PIN) / 4095.0) * 18.0;   // 20..38 psi
    float temp = readTemp();
    Serial.printf("PW,tyre=%.1f,temp=%.2f,rpm=%.0f,adas=%lu\n", tyre, temp, rpm, adasCount);
    lastSend = now;
  }
}

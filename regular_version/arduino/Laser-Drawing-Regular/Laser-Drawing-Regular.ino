#include "parser.h"

void setup() {
  digitalWrite(STEPPER_EN_PIN, HIGH);
  pinMode(STEPPER_EN_PIN, OUTPUT);
  pinMode(IS_EN_JUMPER, INPUT_PULLUP);
  pinMode(LASER_OUT, OUTPUT);
  pinMode(LED_OUT, OUTPUT);
  pinMode(DC_MOTOR_OUT, OUTPUT);
  laser_off();
  dc_motor_off();

  for (byte axis = 0; axis < NUMBER_OF_MOTORS; ++axis) {
    pinMode(DIR_PIN[axis], OUTPUT);
    digitalWrite(DIR_PIN[axis], LOW);
    pinMode(STEP_PIN[axis], OUTPUT);
    digitalWrite(STEP_PIN[axis], LOW);
  }

  input.reserve(35);
  Serial.begin(BAUDRATE);
  blink_led(START_LED_BLINK_NUMBER, START_LED_BLINK_ON, START_LED_BLINK_OFF);
  Serial.println(F("BOOT"));
}

static bool print_active() {
  return print_state == PrintState::DRAWING || print_state == PrintState::FINISHING;
}

static void fault(const __FlashStringHelper* reason) {
  stop_motion();
  Serial.print(F("FAULT "));
  Serial.println(reason);
}

static void receive_parameter() {
  char* end;
  long value = strtol(input.c_str(), &end, 10);
  long minimum = param_index < 4 ? -32768 : param_index < 6 ? 0 : 1;
  long maximum = param_index < 4 ? 32767 : param_index < 6 ? 255 : 65535;
  if (end == input.c_str() || *end != '\0' || value < minimum || value > maximum) {
    getting_params = false;
    fault(F("PARAMS"));
    return;
  }

  if (param_index < 4) {
    border[param_index] = value;
  } else {
    switch (param_index) {
      case 4: LASER_ON_POWER = value; break;
      case 5: FRAME_POWER = value; break;
      case 6: LASER_OFF_RATE = value; break;
      case 7: LASER_ON_RATE = value; break;
      case 8: FRAME_RATE = value; break;
      case 9: MAX_DC_MOTOR_TIME = value; break;
    }
  }

  if (++param_index == PARAMS_NUMBER) {
    getting_params = false;
    if (border[2] <= border[0] || border[3] <= border[1]) {
      fault(F("PARAMS"));
      return;
    }

    update_scales();
    params_configured = true;
    Serial.println(print_state == PrintState::IDLE ? F("IDLE") : F("HOME_REQUIRED"));
  }
}

static bool append_point() {
  if (batch_size >= points_buffer_size)
    return false;

  float point_x = -1;
  float point_y = -1;
  if (input != "None") {
    const char* start = input.c_str();
    char* end;
    float screen_x = strtod(start, &end);
    if (start == end || *end != ',')
      return false;
    start = end + 1;
    float screen_y = strtod(start, &end);
    if (start == end || *end != '\0')
      return false;

    point_x = (screen_y - border[1]) * screen_scale[1];
    point_y = (screen_x - border[0]) * screen_scale[0];
    if (!isfinite(point_x) || !isfinite(point_y))
      return false;
  }

  points[2 * batch_size] = point_x;
  points[2 * batch_size + 1] = point_y;
  ++batch_size;
  return true;
}

static void receive_drawing_command() {
  if (drawing_batch || !is_destination_done) {
    fault(F("UNEXPECTED_DRAWING_COMMAND"));
  } else if (input == BATCH_DONE_KEY && batch_size > 0) {
    drawing_batch = true;
    point_index = 0;
    is_destination_done = points[0] == -1;
    set_destination(points[0], points[1]);
  } else if (input == DRAWING_DONE_KEY && batch_size == 0 && !drawing_frame) {
    drawing_frame = true;
  } else if (input == FRAME_DONE_KEY && batch_size == 0 && drawing_frame) {
    laser_off();
    rate = LASER_OFF_RATE;
    go_home();
    is_destination_done = false;
    dc_motor_on();
    print_state = PrintState::FINISHING;
  } else if (!append_point()) {
    fault(F("INVALID_BATCH"));
  }
}

static void handle_command() {
  if (input == "HELLO") {
    // A new host session cancels any work from the previous session.
    if (print_active() || is_laser_on || is_dc_motor_on || !is_destination_done)
      stop_motion();
    getting_params = false;
    params_configured = false;
    Serial.println(F("READY"));
    return;
  }

  if (getting_params) {
    receive_parameter();
    return;
  }

  if (input == "PING") {
    if (print_active()) {
      last_heartbeat = millis();
      Serial.println(F("PONG"));
    }
    return;
  }

  if (params_configured && (input == RESET_KEY || input == "HOME")) {
    reset();
    Serial.println(F("IDLE"));
    return;
  }

  if (print_state == PrintState::DRAWING) {
    receive_drawing_command();
  } else if (!print_active() && input == PARAMS_KEY) {
    params_configured = false;
    init_params();
  } else if (input == START_KEY) {
    if (params_configured && print_state == PrintState::IDLE &&
        is_destination_done && !is_laser_on && !is_dc_motor_on) {
      init_drawing();
      Serial.println(F("STARTED"));
    } else {
      fault(F("NOT_READY"));
    }
  } else if (params_configured && print_state == PrintState::IDLE) {
    process_input();
  }
}

static void advance_batch() {
  if (in_destination()) {
    laser_on();
    rate = drawing_frame ? FRAME_RATE : LASER_ON_RATE;
  } else {
    laser_off();
    rate = LASER_OFF_RATE;
  }

  point_index += 2;
  if (point_index == 2 * batch_size) {
    Serial.println(ACK_KEY);
    drawing_batch = false;
    point_index = 0;
    batch_size = 0;
    return;
  }

  is_destination_done = points[point_index] == -1;
  if (is_destination_done) {
    laser_off();
    rate = LASER_OFF_RATE;
  }
  set_destination(points[point_index], points[point_index + 1]);
}

void loop() {
  // Expire the job before accepting another heartbeat or moving the head.
  if (print_active() && millis() - last_heartbeat >= HEARTBEAT_TIMEOUT_MS)
    fault(F("LINK_TIMEOUT"));

  if (get_input()) {
    handle_command();
    input = "";
  }

  if (drawing_batch && is_destination_done)
    advance_batch();

  check_dc_motor();
  update_rates();
  if (!is_destination_done)
    move_to_destination();

  if (print_state == PrintState::FINISHING && !is_dc_motor_on && in_destination()) {
    is_destination_done = true;
    print_state = PrintState::IDLE;
    Serial.println(F("DONE"));
  }
}

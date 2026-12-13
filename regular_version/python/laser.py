"""
Filename: laser.py
Purpose: Handle all the laser functions
Author: Amitai Ben Shalom
"""

from enum import Enum, auto
import time

import serial
import serial.tools.list_ports

from consts import *


class PrintPhase(Enum):
    STARTING = auto()
    SENDING = auto()
    WAITING_FOR_BATCH = auto()
    FINISHING = auto()


class Laser:

    def __init__(self, laser_cutting_pos, laser_cutting_size, logger):
        self.laser_cutting_pos = laser_cutting_pos
        self.laser_cutting_size = laser_cutting_size
        self.logger = logger

        self.points = []
        self.frame_points = []
        self.index = 0
        self.mode = "user_points"  # user_points OR frame_points - which to send right now
        self.batch_size = POINTS_BATCH_SIZE

        self.print_phase = None
        self.print_deadline = None
        self.drawing_start_time = None
        self.next_ping = None
        self.pong_deadline = None

        self.arduino = None
        self.configured = False
        self.ready_to_print = False
        self.print_interrupted = False
        self.next_connection_attempt = 0
        self.next_hello = None
        self.handshake_deadline = None
        self.waiting_for_config = False
        self.homing_deadline = None
        self.response_buffer = b""


    def find_arduino_port(self):
        """
        Locate the Arduino's serial port (e.g., ttyUSB0 or ttyACM0 on Linux).
        """
        ports = serial.tools.list_ports.comports()

        for port in ports:
            if "Arduino" in port.description or "ttyUSB" in port.device or "ttyACM" in port.device:
                print(f"Found Arduino on port {port.device}")
                self.logger.info(f"Found Arduino on port: {port.device}")

                return port.device

        return None

    def open_serial_connection(self):
        """
        Open a serial connection to the specified port.
        """
        port = self.find_arduino_port()

        if not port:
            print(f"Error: Arduino not found")
            self.logger.error(f"Error: Arduino not found")
            return None

        connection = serial.Serial(port, BAUDRATE, timeout=0, write_timeout=1)
        self.logger.info("Opened serial port %s", port)
        return connection

    def is_connected(self):
        return self.arduino is not None and self.configured

    def is_ready(self):
        return self.is_connected() and self.ready_to_print and not self.print_interrupted

    def is_homing(self):
        return self.homing_deadline is not None

    def disconnect(self, reason):
        self.logger.error("Arduino connection lost: %s", reason)
        connection = self.arduino
        self.arduino = None
        self.configured = False
        self.ready_to_print = False
        self.waiting_for_config = False
        self.homing_deadline = None
        self.response_buffer = b""
        if self.is_drawing():
            self.print_interrupted = True
            self.end_drawing()

        if connection is not None:
            try:
                connection.close()
            except OSError as error:
                self.logger.warning("Could not close Arduino port: %s", error)

        self.next_connection_attempt = time.monotonic() + ARDUINO_RECONNECT_INTERVAL

    def read_response(self):
        if not self.arduino.is_open:
            raise serial.PortNotOpenError()
        available = self.arduino.in_waiting
        if available:
            self.response_buffer += self.arduino.read(available)

        line, newline, remaining = self.response_buffer.partition(b"\n")
        if newline:
            self.response_buffer = remaining
            return line.strip()

    def check_connection(self):
        """Poll serial negotiation and homing without blocking the UI."""
        try:
            now = time.monotonic()
            if self.arduino is None:
                if now < self.next_connection_attempt:
                    return "NO_ARDUINO"
                self.next_connection_attempt = now + ARDUINO_RECONNECT_INTERVAL
                self.arduino = self.open_serial_connection()
                if self.arduino is None:
                    return "NO_ARDUINO"
                self.next_hello = now
                self.handshake_deadline = now + ARDUINO_READY_TIMEOUT

            response = self.read_response()
            if not self.configured:
                status = self.check_handshake(response, now)
                if status != "HOME_REQUIRED":
                    return status

            if response == b"BOOT":
                self.disconnect("Arduino restarted")
                return "NO_ARDUINO"

            if response is not None and response.startswith(b"FAULT "):
                self.disconnect(response.decode(errors="replace"))
                return "NO_ARDUINO"

            if self.is_homing():
                if response == b"IDLE":
                    self.homing_deadline = None
                    self.print_interrupted = False
                    self.ready_to_print = True
                    self.logger.info("Arduino completed homing")
                elif now >= self.homing_deadline:
                    self.disconnect("Timed out waiting for homing to complete")
                    return "NO_ARDUINO"
                else:
                    return "HOMING"

            if self.is_ready():
                return "READY"
            if self.reset():
                self.logger.info("Started automatic homing after connecting")
                return "HOMING"
            return "NO_ARDUINO"
        except OSError as error:
            self.disconnect(error)
            return "NO_ARDUINO"

    def check_handshake(self, response, now):
        if self.waiting_for_config:
            if response in (b"IDLE", b"HOME_REQUIRED"):
                self.waiting_for_config = False
                self.configured = True
                self.ready_to_print = response == b"IDLE"
                return "READY" if self.is_ready() else "HOME_REQUIRED"
            if response is not None and response.startswith(b"FAULT "):
                self.disconnect(f"Arduino rejected parameters: {response!r}")
                return "NO_ARDUINO"
        elif response == b"READY":
            self.send_initial_parameters()
            self.waiting_for_config = True
            self.handshake_deadline = time.monotonic() + ARDUINO_COMMAND_TIMEOUT
            return "CONNECTING"
        elif now >= self.next_hello and now < self.handshake_deadline:
            # ASCII CAN discards a partial command left by the previous connection.
            self.send_values("\x18HELLO")
            self.next_hello = now + ARDUINO_HELLO_INTERVAL

        if now >= self.handshake_deadline:
            self.disconnect("Timed out waiting for Arduino handshake")
            return "NO_ARDUINO"
        return "CONNECTING"

    def is_drawing(self):
        return self.print_phase is not None

    def send_values(self, *values):
        for value in values:
            self.arduino.write(f"{value}\n".encode())

    def send_initial_parameters(self):
        self.logger.info("Sending initial parameters for Arduino")
        x, y = self.laser_cutting_pos
        width, height = self.laser_cutting_size
        self.send_values(
            "PARAMS", x, y, x + width, y + height, LASER_POWER, FRAME_POWER,
            LASER_OFF_RATE, LASER_ON_RATE, FRAME_RATE, round(MAX_DC_MOTOR_TIME * 1000),
        )

    def reset(self):
        if not self.is_connected() or self.is_homing():
            return False
        try:
            self.send_values("RESET")
            self.end_drawing()
            self.ready_to_print = False
            self.homing_deadline = time.monotonic() + ARDUINO_HOMING_TIMEOUT
            return True
        except OSError as error:
            self.disconnect(error)
            return False

    def init_drawing(self, points, frame_points):
        if not self.is_ready():
            return False
        self.print_phase = PrintPhase.STARTING
        self.ready_to_print = False
        self.points = points
        self.frame_points = frame_points
        try:
            self.send_values("START")
            self.drawing_start_time = time.monotonic()
            self.print_deadline = self.drawing_start_time + ARDUINO_COMMAND_TIMEOUT
            return True
        except OSError as error:
            self.disconnect(error)
            return False

    def check_on_laser(self):
        if not self.is_drawing():
            return "NOT_DRAWING"
        try:
            response = self.read_response()
            now = time.monotonic()
            if response is not None and response.startswith(b"FAULT "):
                self.disconnect(response.decode(errors="replace"))
                return "NO_ARDUINO"

            if self.print_phase == PrintPhase.STARTING:
                if response == b"STARTED":
                    self.print_phase = PrintPhase.SENDING
                    self.print_deadline = None
                    self.next_ping = now
                    response = None
                    self.logger.info("Arduino started the print")
                elif response not in (None, b"PONG"):
                    self.disconnect(f"Expected STARTED, received {response!r}")
                    return "NO_ARDUINO"
                elif now >= self.print_deadline:
                    self.disconnect("Timed out waiting for STARTED")
                    return "NO_ARDUINO"
                else:
                    return "DRAWING"

            if self.print_phase == PrintPhase.FINISHING and response == b"DONE":
                self.logger.info("Arduino finished the print in %.1f seconds", now - self.drawing_start_time)
                self.end_drawing()
                self.ready_to_print = True
                return "SUCCESS"

            if self.print_phase == PrintPhase.WAITING_FOR_BATCH and response == b"OK":
                self.print_phase = PrintPhase.SENDING
                self.print_deadline = None
                response = None

            if self.print_deadline is not None and now >= self.print_deadline:
                self.disconnect(f"Timed out in print phase {self.print_phase.name}")
                return "NO_ARDUINO"

            if response == b"PONG":
                self.pong_deadline = None
            elif response is not None:
                self.disconnect(f"Unexpected response during print: {response!r}")
                return "NO_ARDUINO"

            # Keep one heartbeat in flight so a silent Arduino stops receiving pings.
            if self.pong_deadline is not None:
                if now >= self.pong_deadline:
                    self.disconnect("Timed out waiting for Arduino heartbeat reply")
                    return "NO_ARDUINO"
            elif now >= self.next_ping:
                self.send_values("PING")
                self.next_ping = now + ARDUINO_HEARTBEAT_INTERVAL
                self.pong_deadline = now + ARDUINO_HEARTBEAT_TIMEOUT

            if self.print_phase == PrintPhase.SENDING:
                self.send_next_batch()

            return "DRAWING"
        except OSError as error:
            self.disconnect(error)
            return "NO_ARDUINO"

    def send_next_batch(self):
        points = self.points if self.mode == "user_points" else self.frame_points
        if self.index >= len(points):
            if self.mode == "user_points":
                self.send_values("D_DONE")
                self.mode = "frame_points"
                self.index = 0
            else:
                self.send_values("F_DONE")
                self.print_phase = PrintPhase.FINISHING
                self.print_deadline = time.monotonic() + ARDUINO_FINISH_TIMEOUT
            return

        batch = points[self.index:self.index + self.batch_size]
        for point in batch:
            if point is None:
                self.send_values("None")
            else:
                x, y = point
                self.send_values(f"{x:.6f},{y:.6f}")

        self.send_values("B_DONE")
        self.index += len(batch)
        self.print_phase = PrintPhase.WAITING_FOR_BATCH
        self.print_deadline = time.monotonic() + ARDUINO_DRAWING_BATCH_TIMEOUT

    def end_drawing(self):
        self.print_phase = None
        self.print_deadline = None
        self.points.clear()
        self.frame_points.clear()
        self.index = 0
        self.mode = "user_points"
        self.next_ping = None
        self.pong_deadline = None

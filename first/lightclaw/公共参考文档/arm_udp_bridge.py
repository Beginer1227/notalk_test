#!/usr/bin/env python
# -*- coding: utf-8 -*-

from __future__ import print_function

import argparse
import json
import socket
import sys
import time


class ArmUdpBridge(object):
    def __init__(self, host, port, default_service, default_wait_timeout, min_angle, max_angle):
        self.host = host
        self.port = port
        self.default_service = default_service
        self.default_wait_timeout = float(default_wait_timeout)
        self.min_angle = int(min_angle)
        self.max_angle = int(max_angle)

        self._rospy = None
        self._start_motor_srv = None
        self._ros_node_inited = False

    def _lazy_init_ros(self):
        if self._rospy is not None and self._start_motor_srv is not None:
            return

        import rospy  # type: ignore  # pylint: disable=import-error
        from zeroerr.srv import StartMotor  # type: ignore  # pylint: disable=import-error

        self._rospy = rospy
        self._start_motor_srv = StartMotor

    def _ensure_ros_node(self):
        if self._ros_node_inited:
            return

        rospy = self._rospy
        if not rospy.core.is_initialized():
            rospy.init_node("arm_udp_bridge", anonymous=True)
        self._ros_node_inited = True

    def _call_start_motor(self, service_name, angle, wait_timeout):
        try:
            self._lazy_init_ros()
            self._ensure_ros_node()

            rospy = self._rospy
            start_motor_srv = self._start_motor_srv

            rospy.wait_for_service(service_name, timeout=float(wait_timeout))
            client = rospy.ServiceProxy(service_name, start_motor_srv)
            response = client.call(int(angle))
            return True, "ros_call_ok", str(response)
        except Exception as exc:
            return False, "ros_call_failed", str(exc)

    def _parse_message(self, raw_data):
        if isinstance(raw_data, bytes):
            text = raw_data.decode("utf-8", errors="ignore")
        else:
            text = str(raw_data)

        try:
            payload = json.loads(text)
        except Exception as exc:
            return None, "invalid_json: {0}".format(exc)

        if not isinstance(payload, dict):
            return None, "payload_not_object"

        return payload, "ok"

    def _extract_arm_command(self, payload):
        event = str(payload.get("event", "")).strip()
        action = str(payload.get("action", "")).strip()

        if event not in ("arm_cmd", "arm_start_motor"):
            return None, "ignored_event"
        if event == "arm_cmd" and action and action != "start_motor":
            return None, "ignored_action"

        service_name = str(payload.get("service", self.default_service)).strip() or self.default_service
        wait_timeout = payload.get("wait_timeout_sec", self.default_wait_timeout)

        try:
            angle = int(payload.get("angle"))
        except Exception:
            return None, "invalid_angle"

        if angle < self.min_angle or angle > self.max_angle:
            return None, "angle_out_of_range({0}~{1})".format(self.min_angle, self.max_angle)

        cmd = {
            "service": service_name,
            "angle": angle,
            "wait_timeout_sec": float(wait_timeout),
            "timestamp": int(time.time()),
        }
        return cmd, "ok"

    def run(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((self.host, self.port))
        print("[arm-bridge] listening on udp://{0}:{1}".format(self.host, self.port))
        sys.stdout.flush()

        while True:
            raw_data, addr = sock.recvfrom(65535)
            payload, parse_status = self._parse_message(raw_data)
            if payload is None:
                print("[arm-bridge] drop from {0}: {1}".format(addr, parse_status))
                continue

            cmd, cmd_status = self._extract_arm_command(payload)
            if cmd is None:
                if cmd_status not in ("ignored_event", "ignored_action"):
                    print("[arm-bridge] reject from {0}: {1}".format(addr, cmd_status))
                continue

            ok, reason, detail = self._call_start_motor(
                service_name=cmd["service"],
                angle=cmd["angle"],
                wait_timeout=cmd["wait_timeout_sec"],
            )

            if ok:
                print(
                    "[arm-bridge] executed from {0}: service={1} angle={2}".format(
                        addr,
                        cmd["service"],
                        cmd["angle"],
                    )
                )
            else:
                print(
                    "[arm-bridge] failed from {0}: service={1} angle={2} reason={3} detail={4}".format(
                        addr,
                        cmd["service"],
                        cmd["angle"],
                        reason,
                        detail,
                    )
                )


def parse_args():
    parser = argparse.ArgumentParser(description="UDP bridge for arm start_motor ROS service")
    parser.add_argument("--listen-host", default="0.0.0.0")
    parser.add_argument("--listen-port", type=int, default=5008)
    parser.add_argument("--service-name", default="start_motor")
    parser.add_argument("--wait-timeout-sec", type=float, default=3.0)
    parser.add_argument("--min-angle", type=int, default=0)
    parser.add_argument("--max-angle", type=int, default=120)
    return parser.parse_args()


def main():
    args = parse_args()
    bridge = ArmUdpBridge(
        host=args.listen_host,
        port=args.listen_port,
        default_service=args.service_name,
        default_wait_timeout=args.wait_timeout_sec,
        min_angle=args.min_angle,
        max_angle=args.max_angle,
    )
    bridge.run()


if __name__ == "__main__":
    main()


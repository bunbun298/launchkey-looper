import subprocess
import serial
import time
import threading

MIDI_DEV = "hw:1,0,0"
UART_DEV = "/dev/serial0"
BAUD = 31250

# Control buttons
REC_START_STOP = bytes([0x80, 0x6A, 0x00])
OVERDUB_ON_OFF = bytes([0x80, 0x6B, 0x00])
PLAY_ON_OFF = bytes([0x89, 0x2E, 0x00])
CLEAR_BUTTON = bytes([0x80, 0x6C, 0x7F])

loop_events = []
recording = False
overdub = False
playing = False

loop_start = None
loop_length = None
play_base = None
stop_flag = False

ser = serial.Serial(UART_DEV, BAUD)


def send_midi(data):
    ser.write(data)


def is_control(data, target):
    return data == target


def all_notes_off():
    for ch in range(16):
        send_midi(bytes([0xB0 | ch, 123, 0]))


def current_loop_pos():
    if play_base is None or loop_length is None:
        return 0.0
    return (time.monotonic() - play_base) % loop_length


def player_thread():
    global play_base

    while not stop_flag:
        if not playing or loop_length is None or len(loop_events) == 0:
            time.sleep(0.01)
            continue

        play_base = time.monotonic()
        events_snapshot = sorted(list(loop_events), key=lambda x: x[0])

        for t, data in events_snapshot:
            if not playing or loop_length is None:
                break

            wait = play_base + t - time.monotonic()
            if wait > 0:
                time.sleep(wait)

            if playing:
                send_midi(data)

        if playing and loop_length is not None:
            remain = play_base + loop_length - time.monotonic()
            if remain > 0:
                time.sleep(remain)


def handle_control(data):
    global recording, overdub, playing
    global loop_start, loop_length, play_base, loop_events

    if is_control(data, REC_START_STOP):
        if not recording and loop_length is None:
            loop_events.clear()
            loop_start = time.monotonic()
            loop_length = None
            play_base = None
            recording = True
            overdub = False
            playing = False
            all_notes_off()
            print("REC START")
            return True

        if recording and loop_length is None:
            loop_length = time.monotonic() - loop_start
            recording = False
            playing = True
            play_base = time.monotonic()
            print("REC STOP / LOOP START length=%.2f sec" % loop_length)
            return True

        return True

    if is_control(data, OVERDUB_ON_OFF):
        if loop_length is not None:
            overdub = not overdub
            print("OVERDUB", "ON" if overdub else "OFF")
        return True

    if is_control(data, PLAY_ON_OFF):
        if loop_length is not None:
            playing = not playing
            if playing:
                play_base = time.monotonic()
            else:
                all_notes_off()
            print("PLAY", "ON" if playing else "OFF")
        return True

    if is_control(data, CLEAR_BUTTON):
        playing = False
        recording = False
        overdub = False

        loop_events.clear()
        loop_start = None
        loop_length = None
        play_base = None

        all_notes_off()
        print("CLEAR")
        return True

    return False


def main():
    global stop_flag

    threading.Thread(target=player_thread, daemon=True).start()

    p = subprocess.Popen(
        ["amidi", "-p", MIDI_DEV, "-d"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1
    )

    print("Launchkey MIDI Looper started")
    print("REC     : 80 6A 00")
    print("OVERDUB : 80 6B 00")
    print("PLAY    : 89 2E 00")
    print("CLEAR   : 80 6C 7F")

    try:
        for line in p.stdout:
            line = line.strip()
            if not line:
                continue

            try:
                data = bytes(int(x, 16) for x in line.split())
            except ValueError:
                continue

            if handle_control(data):
                continue

            send_midi(data)

            now = time.monotonic()

            if recording and loop_start is not None:
                loop_events.append((now - loop_start, data))

            elif overdub and playing and loop_length is not None:
                t = current_loop_pos()
                loop_events.append((t, data))
                loop_events.sort(key=lambda x: x[0])

            print(data.hex(" ").upper())

    except KeyboardInterrupt:
        print("Stopping...")

    finally:
        stop_flag = True
        all_notes_off()
        p.terminate()
        ser.close()


if __name__ == "__main__":
    main()

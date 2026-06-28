import subprocess
import serial
import time
import threading

MIDI_DEV = "hw:1,0,0"
UART_DEV = "/dev/serial0"
BAUD = 31250

REC_PRESS = bytes([0xB0, 0x6A, 0x00])
REC_RELEASE = bytes([0xB0, 0x6A, 0x7F])

OVERDUB_PRESS = bytes([0xB0, 0x6B, 0x00])
OVERDUB_RELEASE = bytes([0xB0, 0x6B, 0x7F])

PLAY_PRESS = bytes([0xB0, 0x6D, 0x00])
PLAY_RELEASE = bytes([0xB0, 0x6D, 0x7F])

CLEAR_PRESS = bytes([0xB0, 0x6C, 0x00])
CLEAR_RELEASE = bytes([0xB0, 0x6C, 0x7F])

STATE_EMPTY = "EMPTY"
STATE_ARM_RECORD = "ARM_RECORD"
STATE_RECORDING = "RECORDING"
STATE_PLAYING = "PLAYING"
STATE_ARM_OVERDUB = "ARM_OVERDUB"
STATE_OVERDUB = "OVERDUB"
STATE_STOPPED = "STOPPED"

state = STATE_EMPTY

loop_events = []
loop_start = None
loop_length = None
play_base = None

stop_flag = False
lock = threading.Lock()

ser = serial.Serial(UART_DEV, BAUD)


def send_midi(data):
    ser.write(data)


def is_note_on(data):
    return len(data) >= 3 and (data[0] & 0xF0) == 0x90 and data[2] > 0


def all_notes_off():
    for ch in range(16):
        send_midi(bytes([0xB0 | ch, 123, 0]))


def player_thread():
    global play_base

    while not stop_flag:
        with lock:
            can_play = state in (STATE_PLAYING, STATE_ARM_OVERDUB, STATE_OVERDUB)
            length = loop_length
            events_snapshot = sorted(list(loop_events), key=lambda x: x[0])

        if not can_play or length is None or not events_snapshot:
            time.sleep(0.005)
            continue

        cycle_base = time.monotonic()

        with lock:
            play_base = cycle_base

        for t, data in events_snapshot:
            with lock:
                if state not in (STATE_PLAYING, STATE_ARM_OVERDUB, STATE_OVERDUB):
                    break

            wait = cycle_base + t - time.monotonic()
            if wait > 0:
                time.sleep(wait)

            with lock:
                still_playing = state in (STATE_PLAYING, STATE_ARM_OVERDUB, STATE_OVERDUB)

            if still_playing:
                send_midi(data)

        remain = cycle_base + length - time.monotonic()
        if remain > 0:
            time.sleep(remain)


def current_loop_pos(now):
    if play_base is None or loop_length is None:
        return 0.0
    return (now - play_base) % loop_length


def clear_loop():
    global state, loop_start, loop_length, play_base

    state = STATE_EMPTY
    loop_events.clear()
    loop_start = None
    loop_length = None
    play_base = None


def handle_control(data):
    global state, loop_start, loop_length, play_base

    # 押した瞬間は音源へ送らず無視
    if data in (REC_PRESS, OVERDUB_PRESS, PLAY_PRESS, CLEAR_RELEASE):
        return True

    if data == REC_RELEASE:
        now = time.monotonic()

        with lock:
            if state == STATE_EMPTY:
                state = STATE_ARM_RECORD
                print("REC ARMED: next note starts recording")
                return True

            if state == STATE_RECORDING:
                new_length = now - loop_start

                if new_length < 0.3:
                    print("REC STOP ignored: too short")
                    clear_loop()
                    all_notes_off()
                    return True

                loop_length = new_length
                state = STATE_PLAYING
                play_base = time.monotonic()
                print("REC STOP / LOOP START length=%.2f sec" % loop_length)
                return True

            if state in (STATE_PLAYING, STATE_ARM_OVERDUB, STATE_OVERDUB, STATE_STOPPED):
                print("REC ignored: use CLEAR before new recording")
                return True

        return True

    if data == OVERDUB_RELEASE:
        with lock:
            if state in (STATE_PLAYING, STATE_STOPPED) and loop_length is not None:
                state = STATE_ARM_OVERDUB
                if play_base is None:
                    play_base = time.monotonic()
                print("OVERDUB ARMED: next note starts overdub")
                return True

            if state == STATE_OVERDUB:
                state = STATE_PLAYING
                print("OVERDUB STOP")
                return True

            if state == STATE_ARM_OVERDUB:
                state = STATE_PLAYING
                print("OVERDUB CANCELED")
                return True

        return True

    if data == PLAY_PRESS:
        return True

    # PLAYボタンを離したら切替
    if data == PLAY_RELEASE:
        need_all_notes_off = False

        with lock:
            if loop_length is None:
                print("PLAY ignored: no loop")
                return True

            if state in (STATE_PLAYING, STATE_ARM_OVERDUB, STATE_OVERDUB):
                state = STATE_STOPPED
                play_base = None
                need_all_notes_off = True
                print("PLAY OFF")

            elif state == STATE_STOPPED:
                state = STATE_PLAYING
                play_base = time.monotonic()
                print("PLAY ON")

            else:
                print("PLAY ignored in state:", state)

        if need_all_notes_off:
            all_notes_off()

        return True

    if data == CLEAR_PRESS:
        with lock:
            clear_loop()

        all_notes_off()
        print("CLEAR")
        return True

    return False


def main():
    global stop_flag
    global state, loop_start, loop_length, play_base

    threading.Thread(target=player_thread, daemon=True).start()

    p = subprocess.Popen(
        ["amidi", "-p", MIDI_DEV, "-d"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1
    )

    print("Launchkey MIDI Looper started")
    print("REC release : arm record / stop record")
    print("DUB release : arm overdub / stop overdub")
    print("CLEAR       : delete loop")
    print("PLAY release: stop / restart")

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

            now = time.monotonic()

            with lock:
                if state == STATE_ARM_RECORD and is_note_on(data):
                    loop_events.clear()
                    loop_start = now
                    loop_length = None
                    play_base = None
                    state = STATE_RECORDING
                    print("REC START BY NOTE")

                elif state == STATE_ARM_OVERDUB and is_note_on(data):
                    if loop_length is not None:
                        state = STATE_OVERDUB
                        if play_base is None:
                            play_base = now
                        print("OVERDUB START BY NOTE")

                current_state = state
                current_start = loop_start
                current_length = loop_length
                pos = current_loop_pos(now)

            send_midi(data)

            with lock:
                if current_state == STATE_RECORDING and current_start is not None:
                    loop_events.append((now - current_start, data))

                elif current_state == STATE_OVERDUB and current_length is not None:
                    loop_events.append((pos, data))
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
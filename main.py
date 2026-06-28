import subprocess
import serial
import time
import threading

MIDI_PLAY_DEV = "hw:1,0,0"   # keys, pads, PLAY, CLEAR
MIDI_CTRL_DEV = "hw:1,0,1"   # REC, DUB

UART_DEV = "/dev/serial0"
BAUD = 31250
INSTRUMENT_CC = 0x15
current_program = 0
last_sent_program = None

REC_PRESS = bytes([0xB0, 0x6A, 0x00])
REC_RELEASE = bytes([0xB0, 0x6A, 0x7F])

OVERDUB_PRESS = bytes([0xB0, 0x6B, 0x00])
OVERDUB_RELEASE = bytes([0xB0, 0x6B, 0x7F])

PLAY_PRESS = bytes([0xB0, 0x6D, 0x00])
PLAY_RELEASE = bytes([0xB0, 0x6D, 0x7F])

CLEAR_PRESS = bytes([0xB0, 0x6C, 0x00])
CLEAR_RELEASE = bytes([0xB0, 0x6C, 0x7F])
INSTRUMENT_CC = 0x15
last_program = -1
TOUCH_VOLUME_CC = 0x16
touch_velocity = 100
KEYBOARD_VOLUME_CC = 0x17
keyboard_velocity = 100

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

class MidiEvent:
    def __init__(self, time_pos, data, program):
        self.time = time_pos
        self.data = data
        self.program = program

def send_program(program):
    send_midi(bytes([0xC0, program]))

def send_midi(data):
    ser.write(data)


def is_note_on(data):
    return len(data) >= 3 and (data[0] & 0xF0) == 0x90 and data[2] > 0


def all_notes_off():
    for ch in range(16):
        send_midi(bytes([0xB0 | ch, 123, 0]))

def handle_instrument_change(data):
    global last_program

    if len(data) < 3:
        return False

    status = data[0]
    control = data[1]
    value = data[2]

    if status != 0xB0 or control != INSTRUMENT_CC:
        return False

    if value < 1:
        value = 1

    program = value - 1

    if program > 127:
        program = 127

    if last_program == program:
        return True

    last_program = program

    # Program Change ch1
    send_midi(bytes([0xC0, program]))

    print("INSTRUMENT CHANGE: program", program)

    return True

def handle_touch_volume(data):
    global touch_velocity

    if len(data) < 3:
        return False

    if data[0] == 0xB0 and data[1] == TOUCH_VOLUME_CC:
        value = data[2]

        if value < 1:
            value = 1
        if value > 127:
            value = 127

        touch_velocity = value
        print("TOUCH VOLUME:", touch_velocity)
        return True

    return False


def is_touch_pad_note(data):
    if len(data) < 3:
        return False

    status = data[0] & 0xF0
    channel = data[0] & 0x0F

    # Launchkeyのパッドは以前 99 24 63 のようにCh10で出ていたため
    return channel == 9 and status in (0x90, 0x80)


def apply_touch_volume(data):
    if not is_touch_pad_note(data):
        return data

    status = data[0] & 0xF0

    # 押下時 Note On は音量を固定/可変値にする
    if status == 0x90 and data[2] > 0:
        return bytes([data[0], data[1], touch_velocity])

    # 離した時はそのまま
    return data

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

def handle_instrument_change(data):
    global current_program

    if len(data) < 3:
        return False

    if data[0] == 0xB0 and data[1] == INSTRUMENT_CC:
        value = data[2]

        if value < 1:
            value = 1

        current_program = value - 1

        if current_program > 127:
            current_program = 127

        send_midi(bytes([0xC0, current_program]))
        print("INSTRUMENT:", current_program)

        return True

    return False

def handle_keyboard_volume(data):
    global keyboard_velocity

    if len(data) < 3:
        return False

    if data[0] == 0xB0 and data[1] == KEYBOARD_VOLUME_CC:

        value = data[2]

        if value < 1:
            value = 1
        if value > 127:
            value = 127

        keyboard_velocity = value

        print("KEYBOARD VOLUME:", keyboard_velocity)

        return True

    return False

def player_thread():
    global play_base

    while not stop_flag:
        with lock:
            can_play = state in (STATE_PLAYING, STATE_ARM_OVERDUB, STATE_OVERDUB)
            length = loop_length
            events_snapshot = sorted(list(loop_events), key=lambda x: x.time)

        if not can_play or length is None or not events_snapshot:
            time.sleep(0.005)
            continue

        cycle_base = time.monotonic()

        with lock:
            play_base = cycle_base

        for event in events_snapshot:
            t = event.time
            data = event.data
            program = event.program
            with lock:
                if state not in (STATE_PLAYING, STATE_ARM_OVERDUB, STATE_OVERDUB):
                    break

            wait = cycle_base + t - time.monotonic()
            if wait > 0:
                time.sleep(wait)

            with lock:
                still_playing = state in (STATE_PLAYING, STATE_ARM_OVERDUB, STATE_OVERDUB)

            if still_playing:
                send_midi(bytes([0xC0, program]))
                send_midi(data)

        remain = cycle_base + length - time.monotonic()
        if remain > 0:
            time.sleep(remain)


def handle_control(data):
    global state, loop_start, loop_length, play_base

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


def process_midi(data):
    global state, loop_start, loop_length, play_base

    if handle_control(data):
        return
    
    if handle_instrument_change(data):
        return
    if handle_keyboard_volume(data):
        return
    
    if handle_touch_volume(data):
        return

    data = apply_touch_volume(data)

    now = time.monotonic()

    # 鍵盤のNote Onだけ音量を設定値にする
    if is_note_on(data):
        channel = data[0] & 0x0F

        # Channel 1 = keyboard
        if channel == 0:
            data = bytes([data[0], data[1], keyboard_velocity])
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
            loop_events.append(MidiEvent(now - current_start, data, current_program))

        elif current_state == STATE_OVERDUB and current_length is not None:
            loop_events.append(MidiEvent(pos, data, current_program))
            loop_events.sort(key=lambda x: x.time)
    if is_note_on(data):
        send_program(current_program)

    if is_note_on(data):
        channel = data[0] & 0x0F
        # チャンネル1(鍵盤)だけベロシティ変更
        if channel == 0:
            data = bytes([data[0], data[1], keyboard_velocity])
    send_midi(data)

    print(data.hex(" ").upper())


def midi_reader(device):
    p = subprocess.Popen(
        ["amidi", "-p", device, "-d"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1
    )

    print("MIDI reader started:", device)

    for line in p.stdout:
        if stop_flag:
            break

        line = line.strip()
        if not line:
            continue

        try:
            data = bytes(int(x, 16) for x in line.split())
        except ValueError:
            continue

        process_midi(data)


def main():
    subprocess.call(["amidi", "-p", "hw:1,0,1", "-S", "90 0C 00"])
    global stop_flag

    threading.Thread(target=player_thread, daemon=True).start()

    threading.Thread(
        target=midi_reader,
        args=(MIDI_PLAY_DEV,),
        daemon=True
    ).start()

    threading.Thread(
        target=midi_reader,
        args=(MIDI_CTRL_DEV,),
        daemon=True
    ).start()

    print("Launchkey MIDI Looper started")
    print("Port1:", MIDI_PLAY_DEV, "keys/pads/PLAY/CLEAR")
    print("Port2:", MIDI_CTRL_DEV, "REC/DUB")
    print("REC release : arm record / stop record")
    print("DUB release : arm overdub / stop overdub")
    print("CLEAR       : delete loop")
    print("PLAY release: stop / restart")

    try:
        while True:
            time.sleep(1)

    except KeyboardInterrupt:
        print("Stopping...")

    finally:
        stop_flag = True
        all_notes_off()
        ser.close()


if __name__ == "__main__":
    main()
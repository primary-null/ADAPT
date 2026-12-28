package org.adaptadb.touch;

import android.os.Looper;
import android.os.SystemClock;
import android.view.InputDevice;
import android.view.InputEvent;
import android.view.MotionEvent;

import java.lang.reflect.Field;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * ADAPT's two-finger touch and double tap, run as the shell user through app_process.
 *
 * Android's own `input` command moves one finger, and two of its taps come too far apart to count
 * as a double tap. This helper puts two fingers down, moves each along a straight line and lifts
 * them, or taps one place twice. It knows nothing else: no keys, no text, no files, no settings,
 * no screen reading.
 *
 * No touch stays behind. The gesture always ends with the last finger up, or with a cancel when
 * anything goes wrong; a watchdog cancels and ends the process if injecting ever hangs. The
 * gesture does not depend on the connection to the computer once it has started.
 *
 * Usage:
 *   app_process -Djava.class.path=JAR / org.adaptadb.touch.AdaptTouch move DISPLAY DURATION_MS AX1 AY1 AX2 AY2 BX1 BY1 BX2 BY2
 *   app_process -Djava.class.path=JAR / org.adaptadb.touch.AdaptTouch doubletap DISPLAY X Y
 */
public final class AdaptTouch {
    static final String MARKER = "ADAPT_TOUCH ";
    static final int EXIT_OK = 0;
    static final int EXIT_FAILED = 1;
    static final int EXIT_USAGE = 2;
    static final int EXIT_OFF_SCREEN = 3;
    static final int EXIT_TIMEOUT = 5;
    static final int MAX_DURATION_MS = 5000;
    static final int STEP_MS = 8;
    static final int GRACE_MS = 3000;
    // Android counts a second touch as a double tap from 40 to 300 ms after the first one is lifted.
    static final int TAP_MS = 40;
    static final int TAP_GAP_MS = 100;
    // InputManager.INJECT_INPUT_EVENT_MODE_*
    static final int ASYNC = 0;
    static final int WAIT_FOR_FINISH = 2;

    private static final AtomicBoolean ENDED = new AtomicBoolean(false);
    private static final Object GESTURE = new Object();
    private static Object manager;
    private static Method inject;
    private static int display;
    private static int deviceId;
    private static long downTime;
    private static volatile boolean down;
    private static volatile int fingers = 2;
    private static final float[] LAST = new float[4];

    private AdaptTouch() { }

    public static void main(String[] args) {
        boolean move = args.length == 11 && "move".equals(args[0]);
        boolean doubleTap = args.length == 4 && "doubletap".equals(args[0]);
        int[] n = new int[args.length];
        try {
            for (int i = 1; i < args.length; i++) {
                n[i] = Integer.parseInt(args[i]);
            }
        } catch (NumberFormatException e) {
            move = false;
            doubleTap = false;
        }
        if (!(move || doubleTap) || n[1] != 0 || (move && (n[2] < 1 || n[2] > MAX_DURATION_MS))) {
            end(EXIT_USAGE, "usage");
            return;
        }
        display = n[1];
        startWatchdog((move ? n[2] : 0) + GRACE_MS);
        try {
            if (Looper.getMainLooper() == null) {
                Looper.prepareMainLooper();
            }
            connect();
            deviceId = touchscreenId();
            int[] size = displaySize();
            if (size == null) {
                end(EXIT_FAILED, "failed display_size");
                return;
            }
            int first = move ? 3 : 2; // where the x, y pairs start
            for (int i = first; i < n.length; i++) {
                if (n[i] < 0 || n[i] >= size[(i - first) % 2]) {
                    end(EXIT_OFF_SCREEN, "off_screen " + size[0] + " " + size[1]);
                    return;
                }
            }
            end(EXIT_OK, "ok " + (move ? gesture(n) : doubleTap(n[2], n[3])));
        } catch (Throwable t) {
            cancel();
            end(EXIT_FAILED, "failed " + describe(t));
        }
    }

    /** Two fingers down, along their lines and up again; returns how many moves were sent. */
    private static int gesture(int[] n) throws Exception {
        int moves = 0;
        try {
            synchronized (GESTURE) {
                place(n, 0f);
                downTime = SystemClock.uptimeMillis();
                down = true;
                send(MotionEvent.ACTION_DOWN, 1, WAIT_FOR_FINISH);
                send(MotionEvent.ACTION_POINTER_DOWN | (1 << MotionEvent.ACTION_POINTER_INDEX_SHIFT), 2, WAIT_FOR_FINISH);
            }
            long begun = SystemClock.uptimeMillis();
            long now = begun;
            while (now < begun + n[2]) {
                Thread.sleep(STEP_MS);
                now = SystemClock.uptimeMillis();
                synchronized (GESTURE) {
                    place(n, Math.min(1f, (now - begun) / (float) n[2]));
                    send(MotionEvent.ACTION_MOVE, 2, ASYNC);
                }
                moves++;
            }
            synchronized (GESTURE) {
                send(MotionEvent.ACTION_POINTER_UP | (1 << MotionEvent.ACTION_POINTER_INDEX_SHIFT), 2, WAIT_FOR_FINISH);
                send(MotionEvent.ACTION_UP, 1, WAIT_FOR_FINISH);
                down = false;
            }
        } finally {
            cancel();
        }
        return moves;
    }

    /** One finger down and up twice on the same place; returns the milliseconds between the touches. */
    private static long doubleTap(int x, int y) throws Exception {
        long lifted = 0;
        long gap = 0;
        fingers = 1;
        LAST[0] = x;
        LAST[1] = y;
        try {
            for (int tap = 0; tap < 2; tap++) {
                if (tap > 0) {
                    Thread.sleep(TAP_GAP_MS);
                }
                synchronized (GESTURE) {
                    downTime = SystemClock.uptimeMillis();
                    gap = downTime - lifted;
                    down = true;
                    send(MotionEvent.ACTION_DOWN, 1, ASYNC);
                }
                Thread.sleep(TAP_MS);
                synchronized (GESTURE) {
                    // Waiting for the app after the first tap could make the second one too late.
                    lifted = SystemClock.uptimeMillis();
                    send(MotionEvent.ACTION_UP, 1, tap == 0 ? ASYNC : WAIT_FOR_FINISH);
                    down = false;
                }
            }
        } finally {
            cancel();
        }
        return gap;
    }

    private static void place(int[] n, float part) {
        for (int i = 0; i < 2; i++) {
            LAST[i] = n[3 + i] + (n[5 + i] - n[3 + i]) * part;
            LAST[2 + i] = n[7 + i] + (n[9 + i] - n[7 + i]) * part;
        }
    }

    /** Ends an unfinished touch; does nothing after a normal end. */
    private static void cancel() {
        synchronized (GESTURE) {
            if (!down) {
                return;
            }
            down = false;
            try {
                send(MotionEvent.ACTION_CANCEL, fingers, ASYNC);
            } catch (Throwable ignored) {
                // The input service itself is gone; there is nothing left to tell.
            }
        }
    }

    private static void send(int action, int count, int mode) throws Exception {
        MotionEvent.PointerProperties[] ids = new MotionEvent.PointerProperties[count];
        MotionEvent.PointerCoords[] at = new MotionEvent.PointerCoords[count];
        for (int i = 0; i < count; i++) {
            ids[i] = new MotionEvent.PointerProperties();
            ids[i].id = i;
            ids[i].toolType = MotionEvent.TOOL_TYPE_FINGER;
            at[i] = new MotionEvent.PointerCoords();
            at[i].x = LAST[2 * i];
            at[i].y = LAST[2 * i + 1];
            at[i].pressure = 1f;
            at[i].size = 1f;
        }
        MotionEvent event = MotionEvent.obtain(downTime, SystemClock.uptimeMillis(), action, count, ids, at, 0, 0,
                1f, 1f, deviceId, 0, InputDevice.SOURCE_TOUCHSCREEN, 0);
        try {
            InputEvent.class.getMethod("setDisplayId", int.class).invoke(event, display);
            if (!Boolean.TRUE.equals(inject.invoke(manager, event, mode)) && action != MotionEvent.ACTION_CANCEL) {
                throw new IllegalStateException("Android did not accept the touch");
            }
        } finally {
            event.recycle();
        }
    }

    /** The input service: InputManagerGlobal on Android 14 and newer, InputManager before. */
    private static void connect() throws Exception {
        Class<?> type;
        try {
            type = Class.forName("android.hardware.input.InputManagerGlobal");
        } catch (ClassNotFoundException e) {
            type = Class.forName("android.hardware.input.InputManager");
        }
        manager = type.getMethod("getInstance").invoke(null);
        inject = type.getMethod("injectInputEvent", InputEvent.class, int.class);
    }

    /** The device `input` uses for its own touches, so `input motionevent` could end this one too. */
    private static int touchscreenId() {
        for (int id : InputDevice.getDeviceIds()) {
            InputDevice device = InputDevice.getDevice(id);
            if (device != null && device.supportsSource(InputDevice.SOURCE_TOUCHSCREEN)) {
                return id;
            }
        }
        return 0;
    }

    /** Width and height in the current rotation, or null when Android does not say. */
    private static int[] displaySize() {
        try {
            Class<?> type = Class.forName("android.hardware.display.DisplayManagerGlobal");
            Object global = type.getMethod("getInstance").invoke(null);
            Object info = type.getMethod("getDisplayInfo", int.class).invoke(global, display);
            Field width = info.getClass().getField("logicalWidth");
            Field height = info.getClass().getField("logicalHeight");
            return new int[] {width.getInt(info), height.getInt(info)};
        } catch (Throwable ignored) {
            return null;
        }
    }

    private static void startWatchdog(final long limitMs) {
        Thread watchdog = new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    Thread.sleep(limitMs);
                } catch (InterruptedException e) {
                    return;
                }
                // The gesture thread may hang inside an injection while it holds the lock, so do
                // not wait for it: a second cancel is harmless, a missing one is not.
                if (down) {
                    try {
                        send(MotionEvent.ACTION_CANCEL, fingers, ASYNC);
                    } catch (Throwable ignored) { }
                }
                end(EXIT_TIMEOUT, "timeout");
            }
        }, "AdaptTouchWatchdog");
        watchdog.setDaemon(true);
        watchdog.start();
    }

    /** Prints one line and ends the process, once. */
    private static void end(int code, String line) {
        if (!ENDED.compareAndSet(false, true)) {
            while (true) {
                try {
                    Thread.sleep(60000);
                } catch (InterruptedException ignored) { }
            }
        }
        System.out.println(MARKER + line);
        System.out.flush();
        Runtime.getRuntime().halt(code);
    }

    private static String describe(Throwable t) {
        while (t instanceof InvocationTargetException && t.getCause() != null) {
            t = t.getCause();
        }
        String text = (t.getClass().getSimpleName() + ": " + t.getMessage()).replaceAll("[\\r\\n]+", " ");
        return text.length() > 200 ? text.substring(0, 200) : text;
    }
}

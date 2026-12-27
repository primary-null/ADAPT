package org.adaptadb.type;

import android.app.AppOpsManager;
import android.app.Application;
import android.app.Instrumentation;
import android.content.AttributionSource;
import android.content.ClipData;
import android.content.ClipDescription;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.ContextWrapper;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.net.LocalServerSocket;
import android.os.Build;
import android.os.IBinder;
import android.os.Looper;
import android.os.PersistableBundle;
import android.os.Process;
import android.os.SystemClock;
import android.view.InputDevice;
import android.view.InputEvent;
import android.view.KeyCharacterMap;
import android.view.KeyEvent;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

/** Unicode paste and key combinations, run as the shell user through app_process. */
public final class AdaptType {
    private static final String MARKER = "ADAPT_TYPE ";
    private static final int EXIT_OK = 0;
    private static final int EXIT_FAILED = 1;
    private static final int EXIT_USAGE = 2;
    private static final int EXIT_CLIPBOARD_BUSY = 3;
    private static final int EXIT_TIMEOUT = 5;
    private static final int MAX_CHARS = 2000;
    private static final int MAX_BYTES = 8192;
    private static final int PASTE_WAIT_MS = 400;
    private static final int TIMEOUT_MS = 8000;
    private static final int CLEANUP_MS = 700;
    private static final int ASYNC = 0;
    private static final int WAIT_FOR_FINISH = 2;
    private static final String DEADLINE = "ADAPT_TYPE_DEADLINE";
    private static final String ENTRY = "org.adaptadb.type.AdaptType";

    private static final AtomicBoolean ENDED = new AtomicBoolean();
    private static final Object STATE = new Object();
    private static final Release[] PRESSED = new Release[5];
    private static volatile ClipboardSwap swap;
    // Keep the socket bound until halt closes it. It prevents overlapping helper pastes.
    private static LocalServerSocket pasteLock;
    private static Object manager;
    private static Method inject;
    private static Method setDisplayId;
    private static int display;

    private AdaptType() { }

    public static void main(String[] args) {
        boolean paste = args.length == 2 && "paste".equals(args[0]);
        int[] keys = parseKeys(args);
        if ((!paste && keys == null) || !args[1].matches("0|[1-9][0-9]{0,3}")) {
            halt(EXIT_USAGE, "usage");
            return;
        }
        String deadline = System.getenv(DEADLINE);
        if (deadline == null) {
            runWorker(args);
            return;
        }
        long remaining = Long.parseLong(deadline) - SystemClock.uptimeMillis();
        if (remaining <= 0) {
            halt(EXIT_TIMEOUT, "timeout");
            return;
        }
        display = Integer.parseInt(args[1]);
        startWatchdog(Math.min(remaining, TIMEOUT_MS));

        int code = EXIT_OK;
        String result = "ok";
        try {
            String text = paste ? readText() : null;
            if (Looper.getMainLooper() == null) {
                Looper.prepareMainLooper();
            }
            connect();
            if (paste) {
                paste(text);
            } else {
                press(keys, ASYNC);
            }
        } catch (InvalidText e) {
            code = EXIT_FAILED;
            result = "failed text_invalid";
        } catch (ClipboardBusy e) {
            code = EXIT_CLIPBOARD_BUSY;
            result = "clipboard_busy " + e.why;
        } catch (Throwable t) {
            code = EXIT_FAILED;
            result = "failed " + className(t);
        } finally {
            if (!ENDED.get()) {
                releaseKeys();
                restoreClipboard();
            }
        }
        if (ENDED.compareAndSet(false, true)) {
            halt(code, result);
        }
        // Keep app_process alive while the watchdog finishes cleanup.
        while (true) {
            SystemClock.sleep(60000);
        }
    }

    private static void runWorker(String[] args) {
        try {
            // adbd sends SIGHUP on disconnect. An ignored signal survives exec.
            String[] prefix = {"/system/bin/sh", "-c", "trap '' HUP; exec \"$@\"", "adapt-type",
                    "/system/bin/app_process", "-Djava.class.path=" + System.getProperty("java.class.path"),
                    "/", ENTRY};
            String[] command = new String[prefix.length + args.length];
            System.arraycopy(prefix, 0, command, 0, prefix.length);
            System.arraycopy(args, 0, command, prefix.length, args.length);
            ProcessBuilder builder = new ProcessBuilder(command)
                    .redirectInput(ProcessBuilder.Redirect.INHERIT)
                    .redirectError(ProcessBuilder.Redirect.INHERIT);
            builder.environment().put(DEADLINE, Long.toString(SystemClock.uptimeMillis() + TIMEOUT_MS));
            java.lang.Process worker = builder.start();
            if (worker.waitFor(TIMEOUT_MS + CLEANUP_MS + 1500, TimeUnit.MILLISECONDS)) {
                try (BufferedReader output = new BufferedReader(
                        new InputStreamReader(worker.getInputStream(), StandardCharsets.UTF_8))) {
                    String line = output.readLine();
                    if (line != null && line.matches(MARKER
                            + "(ok|clipboard_busy [A-Za-z0-9_]+|failed [A-Za-z0-9_]+|usage|timeout)( clipboard_not_restored)?")) {
                        halt(worker.exitValue(), line.substring(MARKER.length()));
                    }
                }
                halt(EXIT_FAILED, "failed worker_result");
            }
            halt(EXIT_TIMEOUT, "timeout");
        } catch (Throwable t) {
            halt(EXIT_FAILED, "failed " + className(t));
        }
    }

    private static int[] parseKeys(String[] args) {
        if (args.length < 4 || args.length > 7 || !"keys".equals(args[0])) {
            return null;
        }
        int[] keys = new int[args.length - 2];
        int meta = 0;
        for (int i = 0; i < keys.length; i++) {
            String value = args[i + 2];
            if (!value.matches("[1-9][0-9]{0,2}")) {
                return null;
            }
            int key = Integer.parseInt(value);
            int modifier = modifierState(key);
            if (i == keys.length - 1 ? modifier != 0 || key > KeyEvent.getMaxKeyCode()
                    : modifier == 0 || (meta & modifier) != 0) {
                return null;
            }
            meta |= modifier;
            keys[i] = key;
        }
        return keys;
    }

    private static String readText() throws IOException, InvalidText {
        byte[] data = new byte[MAX_BYTES + 1];
        int length = 0;
        while (length < data.length) {
            int count = System.in.read(data, length, data.length - length);
            if (count == -1) {
                break;
            }
            length += count;
        }
        if (length == 0 || length > MAX_BYTES) {
            throw new InvalidText();
        }
        String text;
        try {
            text = StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(data, 0, length)).toString();
        } catch (CharacterCodingException e) {
            throw new InvalidText();
        }
        if (text.codePointCount(0, text.length()) > MAX_CHARS) {
            throw new InvalidText();
        }
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            if (c < 32 || (c >= 127 && c <= 159) || c == 0x2028 || c == 0x2029) {
                throw new InvalidText();
            }
        }
        return text;
    }

    private static void paste(String text) throws Exception {
        ClipboardSwap pending;
        try {
            pasteLock = new LocalServerSocket("org.adaptadb.type.clipboard");
            ShellContext context = ShellContext.create();
            pending = new ClipboardSwap(context, text);
        } catch (ClipboardBusy e) {
            throw e;
        } catch (Exception e) {
            // Nothing was written yet.
            throw new ClipboardBusy("setup_" + className(e));
        }
        synchronized (STATE) {
            if (ENDED.get()) {
                return;
            }
            swap = pending;
        }
        pending.write();
        if (!pending.verify()) {
            throw new IllegalStateException();
        }
        press(new int[] {KeyEvent.KEYCODE_PASTE}, WAIT_FOR_FINISH);
        Thread.sleep(PASTE_WAIT_MS);
    }

    private static final class ClipboardSwap {
        private static final String TOKEN = "org.adaptadb.type.CLIP_TOKEN";
        private final ShellContext context;
        private final ClipboardManager clipboard;
        private final ClipData original;
        private final ClipData temporary;
        private final String text;
        private final String label = "ADAPT " + UUID.randomUUID();
        private final AtomicBoolean restoring = new AtomicBoolean();
        private volatile boolean writeReturned;
        private volatile boolean verified;
        private volatile boolean restored;

        ClipboardSwap(ShellContext context, String text) throws ClipboardBusy {
            this.context = context;
            this.text = text;
            clipboard = (ClipboardManager) context.getSystemService(Context.CLIPBOARD_SERVICE);
            requireReadable();
            ClipDescription description = clipboard.getPrimaryClipDescription();
            if (description != null && (description.hasMimeType(ClipDescription.MIMETYPE_TEXT_URILIST)
                    || description.hasMimeType(ClipDescription.MIMETYPE_TEXT_INTENT))) {
                throw new ClipboardBusy("content");
            }
            original = read();
            if (original == null && description != null) {
                throw new ClipboardBusy("unreadable");
            }
            if (original != null) {
                for (int i = 0; i < original.getItemCount(); i++) {
                    ClipData.Item item = original.getItemAt(i);
                    if (item.getUri() != null || item.getIntent() != null) {
                        throw new ClipboardBusy("content");
                    }
                }
            }
            temporary = ClipData.newPlainText(label, text);
            PersistableBundle extras = new PersistableBundle();
            extras.putBoolean("android.content.extra.IS_SENSITIVE", true);
            extras.putString(TOKEN, label);
            temporary.getDescription().setExtras(extras);
        }

        private void requireReadable() throws ClipboardBusy {
            // Android also returns null for denied reads. Check the common denial cases first.
            AppOpsManager ops = context.getSystemService(AppOpsManager.class);
            if (ops == null) {
                throw new ClipboardBusy("no_service");
            }
            if (deviceLocked()) {
                throw new ClipboardBusy("locked");
            }
            if (context.getPackageManager().checkPermission("android.permission.READ_CLIPBOARD_IN_BACKGROUND",
                    ShellContext.PACKAGE) != PackageManager.PERMISSION_GRANTED) {
                throw new ClipboardBusy("no_permission");
            }
            if (ops.unsafeCheckOpNoThrow("android:read_clipboard", ShellContext.UID, ShellContext.PACKAGE)
                    != AppOpsManager.MODE_ALLOWED) {
                throw new ClipboardBusy("not_allowed");
            }
        }

        private static boolean deviceLocked() throws ClipboardBusy {
            // KeyguardManager needs a full app process on Android 17, so ask the service behind it.
            try {
                IBinder binder = (IBinder) Class.forName("android.os.ServiceManager")
                        .getMethod("getService", String.class).invoke(null, "trust");
                Object trust = Class.forName("android.app.trust.ITrustManager$Stub")
                        .getMethod("asInterface", IBinder.class).invoke(null, binder);
                for (Method method : Class.forName("android.app.trust.ITrustManager").getMethods()) {
                    if ("isDeviceLocked".equals(method.getName())) {
                        // (user) before Android 14, then (user, device); both are 0 here.
                        Object[] zeros = new Object[method.getParameterCount()];
                        Arrays.fill(zeros, 0);
                        return (Boolean) method.invoke(trust, zeros);
                    }
                }
            } catch (ReflectiveOperationException | RuntimeException e) {
                throw new ClipboardBusy("lock_" + className(e));
            }
            throw new ClipboardBusy("lock_unknown");
        }

        private ClipData read() throws ClipboardBusy {
            ClipData clip = clipboard.getPrimaryClip();
            if (clip == null) {
                requireReadable();
                if (clipboard.hasPrimaryClip()) {
                    throw new ClipboardBusy("unreadable");
                }
            }
            return clip;
        }

        void write() {
            try {
                if (!ENDED.get()) {
                    clipboard.setPrimaryClip(temporary);
                }
            } finally {
                writeReturned = true;
            }
        }

        private boolean hasText(ClipData clip) {
            if (clip == null || clip.getItemCount() != 1) {
                return false;
            }
            ClipData.Item item = clip.getItemAt(0);
            CharSequence content = item.getText();
            return item.getUri() == null && item.getIntent() == null && content != null && text.contentEquals(content);
        }

        private boolean owns(ClipData clip) {
            // A separate copy of the same text must be left alone.
            if (clip == null) {
                return false;
            }
            ClipDescription description = clip.getDescription();
            CharSequence clipLabel = description.getLabel();
            PersistableBundle extras = description.getExtras();
            return (clipLabel != null && label.contentEquals(clipLabel))
                    || (extras != null && label.equals(extras.getString(TOKEN)));
        }

        boolean verify() {
            try {
                ClipData clip = read();
                verified = owns(clip) && hasText(clip);
                return verified;
            } catch (ClipboardBusy e) {
                return false;
            }
        }

        void restore() throws ClipboardBusy {
            if (restored) {
                return;
            }
            ClipData current = read();
            if (!owns(current) || (verified && !hasText(current))) {
                restored = writeReturned && (verified || !hasText(current));
            } else if (restoring.compareAndSet(false, true)) {
                if (original == null) {
                    clipboard.clearPrimaryClip();
                } else {
                    clipboard.setPrimaryClip(original);
                }
                restored = !owns(read());
            }
        }
    }

    private static void restoreClipboard() {
        ClipboardSwap pending = swap;
        if (pending != null) {
            try {
                pending.restore();
            } catch (Throwable ignored) {
                // The result line reports an unconfirmed restoration.
            }
        }
    }

    private static int modifierState(int key) {
        switch (key) {
            case KeyEvent.KEYCODE_CTRL_LEFT: return KeyEvent.META_CTRL_ON | KeyEvent.META_CTRL_LEFT_ON;
            case KeyEvent.KEYCODE_ALT_LEFT: return KeyEvent.META_ALT_ON | KeyEvent.META_ALT_LEFT_ON;
            case KeyEvent.KEYCODE_SHIFT_LEFT: return KeyEvent.META_SHIFT_ON | KeyEvent.META_SHIFT_LEFT_ON;
            case KeyEvent.KEYCODE_META_LEFT: return KeyEvent.META_META_ON | KeyEvent.META_META_LEFT_ON;
            default: return 0;
        }
    }

    private static void press(int[] keys, int mode) throws Exception {
        long downTime = SystemClock.uptimeMillis();
        int meta = 0;
        for (int i = 0; i < keys.length; i++) {
            int key = keys[i];
            meta |= modifierState(key);
            Release release = new Release(downTime, key, meta);
            synchronized (STATE) {
                if (ENDED.get()) {
                    return;
                }
                // Record the key before calling Android in case it hangs after accepting the event.
                PRESSED[i] = release;
            }
            if (!ENDED.get()) {
                send(downTime, KeyEvent.ACTION_DOWN, key, meta, mode);
            }
        }
        for (int i = keys.length - 1; i >= 0; i--) {
            release(i, mode);
        }
    }

    private static final class Release {
        final long downTime;
        final int key;
        final int meta;

        Release(long downTime, int key, int meta) {
            this.downTime = downTime;
            this.key = key;
            this.meta = meta;
        }
    }

    private static void release(int index, int mode) throws Exception {
        Release event;
        synchronized (STATE) {
            event = PRESSED[index];
        }
        if (event != null) {
            send(event.downTime, KeyEvent.ACTION_UP, event.key, event.meta, mode);
            synchronized (STATE) {
                PRESSED[index] = null;
            }
        }
    }

    private static void releaseKeys() {
        for (int i = PRESSED.length - 1; i >= 0; i--) {
            try {
                release(i, ASYNC);
            } catch (Throwable ignored) {
                // Keep trying the other keys if Android rejects an up event.
            }
        }
    }

    private static void send(long downTime, int action, int key, int meta, int mode) throws Exception {
        KeyEvent event = new KeyEvent(downTime, SystemClock.uptimeMillis(), action, key, 0, meta,
                KeyCharacterMap.VIRTUAL_KEYBOARD, 0, 0, InputDevice.SOURCE_KEYBOARD);
        setDisplayId.invoke(event, display);
        if (!Boolean.TRUE.equals(inject.invoke(manager, event, mode))) {
            throw new IllegalStateException();
        }
    }

    private static void connect() throws Exception {
        Class<?> type;
        try {
            type = Class.forName("android.hardware.input.InputManagerGlobal");
        } catch (ClassNotFoundException e) {
            type = Class.forName("android.hardware.input.InputManager");
        }
        manager = type.getMethod("getInstance").invoke(null);
        inject = type.getMethod("injectInputEvent", InputEvent.class, int.class);
        setDisplayId = InputEvent.class.getMethod("setDisplayId", int.class);
    }

    private static final class ShellContext extends ContextWrapper {
        static final String PACKAGE = "com.android.shell";
        static final int UID = 2000;

        private ShellContext(Context system) {
            super(system);
        }

        static ShellContext create() throws Exception {
            if (Process.myUid() != UID) {
                throw new ClipboardBusy("not_shell");
            }
            Class<?> type = Class.forName("android.app.ActivityThread");
            Constructor<?> constructor = type.getDeclaredConstructor();
            constructor.setAccessible(true);
            Object thread = constructor.newInstance();
            field(type, "sCurrentActivityThread").set(null, thread);
            field(type, "mSystemThread").setBoolean(thread, true);
            if (Build.VERSION.SDK_INT >= 31) {
                // Samsung's display and clipboard services may look up the process configuration.
                Field controller = field(type, "mConfigurationController");
                Class<?> threadInterface = Class.forName("android.app.ActivityThreadInternal");
                Constructor<?> factory = controller.getType().getDeclaredConstructor(threadInterface);
                factory.setAccessible(true);
                controller.set(thread, factory.newInstance(thread));
            }
            Context system = (Context) type.getMethod("getSystemContext").invoke(thread);
            ShellContext shell = new ShellContext(system);
            Field bound = field(type, "mBoundApplication");
            Constructor<?> bind = bound.getType().getDeclaredConstructor();
            bind.setAccessible(true);
            Object app = bind.newInstance();
            field(bound.getType(), "appInfo").set(app, shell.getApplicationInfo());
            bound.set(thread, app);
            // Vendor clipboard code can also get its context from ActivityThread.currentApplication.
            Application application = Instrumentation.newApplication(Application.class, shell);
            field(type, "mInitialApplication").set(thread, application);
            return shell;
        }

        @Override
        public String getPackageName() {
            return PACKAGE;
        }

        @Override
        public String getOpPackageName() {
            return PACKAGE;
        }

        @Override
        public AttributionSource getAttributionSource() {
            return new AttributionSource.Builder(UID).setPackageName(PACKAGE).build();
        }

        @Override
        public int getDeviceId() {
            return 0;
        }

        @Override
        public Context getApplicationContext() {
            return this;
        }

        @Override
        public ApplicationInfo getApplicationInfo() {
            try {
                return getPackageManager().getApplicationInfo(PACKAGE, 0);
            } catch (PackageManager.NameNotFoundException e) {
                throw new IllegalStateException();
            }
        }

        @Override
        public Object getSystemService(String name) {
            Object service = super.getSystemService(name);
            if (service != null && (Context.CLIPBOARD_SERVICE.equals(name) || "semclipboard".equals(name))) {
                try {
                    field(service.getClass(), "mContext").set(service, this);
                } catch (ReflectiveOperationException e) {
                    throw new IllegalStateException(e);
                }
            }
            return service;
        }
    }

    private static Field field(Class<?> type, String name) throws NoSuchFieldException {
        Field field = type.getDeclaredField(name);
        field.setAccessible(true);
        return field;
    }

    private static void startWatchdog(long limit) {
        daemon("AdaptTypeWatchdog", () -> {
            SystemClock.sleep(limit);
            synchronized (STATE) {
                if (!ENDED.compareAndSet(false, true)) {
                    return;
                }
            }
            // Don't let one stalled service stop us cleaning up the other.
            CountDownLatch cleanup = new CountDownLatch(2);
            daemon("AdaptTypeKeyCleanup", () -> {
                try {
                    releaseKeys();
                } finally {
                    cleanup.countDown();
                }
            });
            daemon("AdaptTypeClipboardCleanup", () -> {
                try {
                    restoreClipboard();
                } finally {
                    cleanup.countDown();
                }
            });
            try {
                cleanup.await(CLEANUP_MS, TimeUnit.MILLISECONDS);
            } catch (InterruptedException ignored) { }
            halt(EXIT_TIMEOUT, "timeout");
        });
    }

    private static void daemon(String name, Runnable task) {
        Thread thread = new Thread(task, name);
        thread.setDaemon(true);
        thread.start();
    }

    private static void halt(int code, String result) {
        ClipboardSwap pending = swap;
        String suffix = pending != null && !pending.restored ? " clipboard_not_restored" : "";
        System.out.println(MARKER + result + suffix);
        System.out.flush();
        Runtime.getRuntime().halt(code);
    }

    private static String className(Throwable t) {
        while (t instanceof InvocationTargetException && t.getCause() != null) {
            t = t.getCause();
        }
        String name = t.getClass().getSimpleName();
        return name.matches("[A-Za-z0-9_]+") ? name : "exception";
    }

    /** ADAPT cannot save and put back the clipboard, so it does not touch it. */
    private static final class ClipboardBusy extends Exception {
        final String why;

        ClipboardBusy(String why) {
            this.why = why;
        }
    }
    private static final class InvalidText extends Exception { }
}

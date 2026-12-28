package org.adaptadb.ui;

import android.accessibilityservice.AccessibilityServiceInfo;
import android.app.UiAutomation;
import android.content.Context;
import android.content.ContextWrapper;
import android.graphics.Rect;
import android.os.Build;
import android.os.HandlerThread;
import android.os.Looper;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;

import org.json.JSONArray;
import org.json.JSONObject;

import java.lang.reflect.Constructor;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * ADAPT's read-only screen reader, run as the shell user through app_process.
 *
 * It registers its own UiAutomation client (the same one `uiautomator dump` uses), reads every
 * interactive window without waiting for the screen to go idle, prints one JSON line on stdout
 * and always unregisters. A watchdog unregisters and halts the process after a hard time limit,
 * so the helper can never leave a stale UiAutomation registration behind. It performs no input,
 * writes no files and changes no settings.
 *
 * Usage: app_process -Djava.class.path=JAR / org.adaptadb.ui.AdaptUiBridge dump TIMEOUT_MS MAX_NODES [DISPLAY]
 * https://developer.android.com/reference/android/app/UiAutomation#getWindowsOnAllDisplays()
 */
public final class AdaptUiBridge {
    static final String MARKER = "ADAPT_UI_JSON ";
    static final int SCHEMA = 1;
    static final int EXIT_OK = 0;
    static final int EXIT_FAILED = 1;
    static final int EXIT_USAGE = 2;
    static final int EXIT_BUSY = 3;
    static final int EXIT_NO_WINDOW = 4;
    static final int EXIT_TIMEOUT = 5;
    static final int EXIT_CONNECT = 6;
    static final int EXIT_DISPLAY_UNSUPPORTED = 7;
    static final int MAX_DEPTH = 120;
    static final int MAX_VISITED = 6000;
    // UiAutomation.FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES (API 24): keep the user's own
    // accessibility services (TalkBack, switch access) running while the helper is connected.
    static final int FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES = 1;

    private static final AtomicBoolean FINISHED = new AtomicBoolean(false);
    private static volatile UiAutomation automation;
    private static volatile String constructorUsed = "none";

    private AdaptUiBridge() { }

    public static void main(String[] args) {
        if ((args.length != 3 && args.length != 4) || !"dump".equals(args[0])) {
            finish(EXIT_USAGE, error("usage", "usage: dump TIMEOUT_MS MAX_NODES [DISPLAY]"));
            return;
        }
        final long timeoutMs;
        final int maxNodes;
        try {
            timeoutMs = Long.parseLong(args[1]);
            maxNodes = Integer.parseInt(args[2]);
        } catch (NumberFormatException e) {
            finish(EXIT_USAGE, error("usage", "TIMEOUT_MS and MAX_NODES must be integers"));
            return;
        }
        if (timeoutMs < 1 || timeoutMs > 60000 || maxNodes < 1 || maxNodes > 5000) {
            finish(EXIT_USAGE, error("usage", "TIMEOUT_MS 1-60000, MAX_NODES 1-5000"));
            return;
        }
        final int display;
        try {
            display = args.length == 4 ? Integer.parseInt(args[3]) : 0;
            if (display < 0) {
                throw new NumberFormatException();
            }
        } catch (NumberFormatException e) {
            finish(EXIT_USAGE, error("usage", "DISPLAY must be an integer from 0 to 2147483647"));
            return;
        }
        if (display != 0 && Build.VERSION.SDK_INT < 30) {
            finish(EXIT_DISPLAY_UNSUPPORTED, error("display_unsupported", "Reading a secondary display requires Android 11 or newer."));
            return;
        }
        startWatchdog(timeoutMs);
        long started = System.nanoTime();
        // app_process starts without a main looper. Android 17's accessibility client builds a
        // Handler on it while connecting and crashes on null, so give the process one, as the
        // stock uiautomator launcher does. It is never looped: nothing here needs main-thread work.
        if (Looper.getMainLooper() == null) {
            try {
                Looper.prepareMainLooper();
            } catch (IllegalStateException alreadyPrepared) {
                // another path prepared it first; that is all we need
            }
        }
        HandlerThread thread = new HandlerThread("AdaptUiBridge");
        thread.setDaemon(true);
        thread.start();
        try {
            UiAutomation ua = create(thread.getLooper());
            automation = ua;
            connect(ua);
            AccessibilityServiceInfo info = ua.getServiceInfo();
            if (info != null) {
                info.flags |= AccessibilityServiceInfo.FLAG_RETRIEVE_INTERACTIVE_WINDOWS
                        | AccessibilityServiceInfo.FLAG_INCLUDE_NOT_IMPORTANT_VIEWS
                        | AccessibilityServiceInfo.FLAG_REPORT_VIEW_IDS;
                ua.setServiceInfo(info);
            }
            JSONObject result = read(ua, maxNodes, display);
            result.put("elapsed_ms", (System.nanoTime() - started) / 1000000L);
            int code = result.getJSONArray("windows").length() == 0 ? EXIT_NO_WINDOW : EXIT_OK;
            if (code == EXIT_NO_WINDOW) {
                result = error("no_window", "no window to read: the screen is off or locked, or a transition was in progress");
            }
            disconnect();
            finish(code, result);
        } catch (Throwable t) {
            disconnect();
            if (isAlreadyRegistered(t)) {
                finish(EXIT_BUSY, error("busy", "another UiAutomation client is already registered"));
            } else if (t instanceof ConnectFailure) {
                finish(EXIT_CONNECT, error("connect", describe(t.getCause() != null ? t.getCause() : t)));
            } else {
                finish(EXIT_FAILED, error("failed", describe(t)));
            }
        }
    }

    /**
     * Ends the process once: whichever of main and the watchdog claims the result first prints
     * and halts. The other thread parks here until the halt, so it can neither print a second
     * line nor let the VM exit before the winner has printed.
     */
    private static void finish(int code, JSONObject payload) {
        if (!FINISHED.compareAndSet(false, true)) {
            park();
        }
        emit(code, payload);
    }

    private static void park() {
        while (true) {
            try {
                Thread.sleep(60000);
            } catch (InterruptedException ignored) { }
        }
    }

    private static void emit(int code, JSONObject payload) {
        try {
            payload.put("schema", SCHEMA);
            payload.put("constructor", constructorUsed);
        } catch (Exception ignored) { }
        System.out.println(MARKER + payload.toString());
        System.out.flush();
        Runtime.getRuntime().halt(code);
    }

    private static void startWatchdog(final long timeoutMs) {
        Thread watchdog = new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    Thread.sleep(timeoutMs);
                } catch (InterruptedException e) {
                    return;
                }
                // Claim the result before unregistering: the main thread may see the disconnect
                // as an exception, and must not report it as a plain failure.
                if (!FINISHED.compareAndSet(false, true)) {
                    return; // main is already printing its result and halting
                }
                disconnect();
                emit(EXIT_TIMEOUT, error("timeout", "helper did not finish within " + timeoutMs + " ms"));
            }
        }, "AdaptUiBridgeWatchdog");
        watchdog.setDaemon(true);
        watchdog.start();
    }

    private static void disconnect() {
        UiAutomation ua = automation;
        automation = null;
        if (ua == null) {
            return;
        }
        try {
            Method method = UiAutomation.class.getDeclaredMethod("disconnect");
            method.setAccessible(true);
            method.invoke(ua);
        } catch (Throwable ignored) {
            // Not connected (yet), or already disconnected. Process exit drops the binder,
            // and the system unregisters a client whose process died.
        }
    }

    // ------------------------------------------------------------------ connection

    static final class ConnectFailure extends Exception {
        ConnectFailure(Throwable cause) { super(cause); }
    }

    /**
     * Builds a UiAutomation over a fresh UiAutomationConnection (both hidden). Constructors tried:
     * (Looper, IUiAutomationConnection) up to and including current releases (deprecated on API 34+),
     * the private (int displayId, Looper, IUiAutomationConnection) added on API 34, then
     * (Context, IUiAutomationConnection) with a minimal context on the given looper.
     */
    private static UiAutomation create(final Looper looper) throws Exception {
        Class<?> connectionClass = Class.forName("android.app.UiAutomationConnection");
        Class<?> connectionInterface = Class.forName("android.app.IUiAutomationConnection");
        Constructor<?> connectionConstructor = connectionClass.getDeclaredConstructor();
        connectionConstructor.setAccessible(true);
        Object connection = connectionConstructor.newInstance();
        List<String> failures = new ArrayList<String>();
        try {
            Constructor<UiAutomation> c = UiAutomation.class.getDeclaredConstructor(Looper.class, connectionInterface);
            c.setAccessible(true);
            constructorUsed = "looper";
            return c.newInstance(looper, connection);
        } catch (Throwable t) {
            failures.add("looper: " + describe(t));
        }
        try {
            Constructor<UiAutomation> c = UiAutomation.class.getDeclaredConstructor(int.class, Looper.class, connectionInterface);
            c.setAccessible(true);
            constructorUsed = "display_looper";
            return c.newInstance(0, looper, connection);
        } catch (Throwable t) {
            failures.add("display_looper: " + describe(t));
        }
        try {
            Constructor<UiAutomation> c = UiAutomation.class.getDeclaredConstructor(Context.class, connectionInterface);
            c.setAccessible(true);
            constructorUsed = "context";
            return c.newInstance(new LooperContext(looper), connection);
        } catch (Throwable t) {
            failures.add("context: " + describe(t));
        }
        constructorUsed = "none";
        throw new IllegalStateException("no usable UiAutomation constructor: " + failures);
    }

    /** The smallest context the (Context, connection) constructor reads: its looper and display. */
    static final class LooperContext extends ContextWrapper {
        private final Looper looper;
        LooperContext(Looper looper) { super(null); this.looper = looper; }
        @Override public Looper getMainLooper() { return looper; }
        @Override public Context getApplicationContext() { return this; }
        /** Hidden on some SDK stubs; overrides Context.getDisplayId() at run time. */
        public int getDisplayId() { return 0; }
        @Override public Object getSystemService(String name) { return null; }
        @Override public String getSystemServiceName(Class<?> serviceClass) { return null; }
        @Override public String getPackageName() { return "com.android.shell"; }
        @Override public String getOpPackageName() { return "com.android.shell"; }
    }

    private static void connect(UiAutomation ua) throws Exception {
        try {
            Method withFlags = UiAutomation.class.getDeclaredMethod("connect", int.class);
            withFlags.setAccessible(true);
            withFlags.invoke(ua, FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES);
            return;
        } catch (NoSuchMethodException e) {
            // fall through to connect()
        } catch (InvocationTargetException e) {
            throw wrapConnect(e.getCause());
        }
        try {
            Method plain = UiAutomation.class.getDeclaredMethod("connect");
            plain.setAccessible(true);
            plain.invoke(ua);
        } catch (InvocationTargetException e) {
            throw wrapConnect(e.getCause());
        }
    }

    private static Exception wrapConnect(Throwable cause) {
        if (isAlreadyRegistered(cause)) {
            return new IllegalStateException("already registered", cause);
        }
        return new ConnectFailure(cause);
    }

    static boolean isAlreadyRegistered(Throwable t) {
        for (Throwable cur = t; cur != null; cur = cur.getCause()) {
            String message = cur.getMessage();
            if (message != null && message.toLowerCase().contains("already registered")) {
                return true;
            }
            if (cur.getCause() == cur) {
                break;
            }
        }
        return false;
    }

    // ------------------------------------------------------------------ reading

    static final class Win {
        final AccessibilityWindowInfo info;
        final AccessibilityNodeInfo root;
        Win(AccessibilityWindowInfo info, AccessibilityNodeInfo root) { this.info = info; this.root = root; }
    }

    private static JSONObject read(UiAutomation ua, int maxNodes, int display) throws Exception {
        List<Win> wins = new ArrayList<Win>();
        String mode = "windows";
        // Right after the client registers, the window list fills in over a few frames: it can be
        // empty, or hold only the status bar before the app's (active) window appears. Retry
        // briefly until the active window is there, never waiting for the screen to go idle.
        for (int attempt = 0; attempt < 10; attempt++) {
            if (attempt > 0) {
                Thread.sleep(100);
            }
            List<AccessibilityWindowInfo> windows = null;
            if (display == 0) {
                try {
                    windows = ua.getWindows();
                } catch (Throwable ignored) { }
            } else {
                windows = ua.getWindowsOnAllDisplays().get(display);
            }
            List<Win> found = new ArrayList<Win>();
            boolean active = false;
            boolean application = false;
            if (windows != null) {
                for (AccessibilityWindowInfo w : windows) {
                    AccessibilityNodeInfo root = w.getRoot();
                    if (root != null) {
                        found.add(new Win(w, root));
                        active |= w.isActive();
                        application |= display != 0 && w.getType() == AccessibilityWindowInfo.TYPE_APPLICATION;
                    }
                }
            }
            if (display != 0 || !found.isEmpty()) {
                wins = found;
            }
            if (active || application) {
                break;
            }
        }
        boolean haveActive = false;
        for (Win w : wins) {
            haveActive |= w.info != null && w.info.isActive();
        }
        Win displayActive = null;
        if (!haveActive && display != 0) {
            displayActive = chooseDisplayActive(wins);
        } else if (!haveActive) {
            for (int attempt = 0; attempt < 5; attempt++) {
                if (attempt > 0) {
                    Thread.sleep(100);
                }
                AccessibilityNodeInfo root = ua.getRootInActiveWindow();
                if (root != null) {
                    mode = wins.isEmpty() ? "active_root" : "windows+active_root";
                    wins.add(0, new Win(null, root));
                    break;
                }
            }
        }
        JSONArray windowsJson = new JSONArray();
        JSONArray nodesJson = new JSONArray();
        JSONArray parents = new JSONArray(); // of every visited node, by its number; -1 for a window's root
        JSONArray scrollable = new JSONArray(); // numbers of the visited nodes that scroll
        int[] counters = new int[] {0, 0}; // visited, emitted
        boolean truncated = false;
        for (int i = 0; i < wins.size(); i++) {
            Win win = wins.get(i);
            JSONObject wj = new JSONObject();
            Rect clip = null;
            if (win.info != null) {
                clip = new Rect();
                win.info.getBoundsInScreen(clip);
                wj.put("id", win.info.getId());
                wj.put("type", windowType(win.info.getType()));
                wj.put("layer", win.info.getLayer());
                wj.put("active", win == displayActive || win.info.isActive());
                wj.put("focused", win.info.isFocused());
                CharSequence title = win.info.getTitle();
                wj.put("title", title == null ? "" : title.toString());
                wj.put("bounds", rect(clip));
                if (clip.isEmpty()) {
                    clip = null;
                }
            } else {
                wj.put("type", "active_root");
                wj.put("active", true);
            }
            CharSequence pkg = win.root.getPackageName();
            wj.put("package", pkg == null ? "" : pkg.toString());
            windowsJson.put(wj);
            if (!truncated) {
                truncated = walk(win.root, i, clip, 0, maxNodes, counters, nodesJson, -1, parents, scrollable);
            }
        }
        JSONObject out = new JSONObject();
        out.put("ok", true);
        out.put("mode", mode);
        out.put("windows", windowsJson);
        out.put("nodes", nodesJson);
        out.put("visited", counters[0]);
        out.put("parents", parents);
        out.put("scrollable", scrollable);
        out.put("truncated", truncated);
        return out;
    }

    private static Win chooseDisplayActive(List<Win> wins) {
        // Android can make a window on another display active. The list is already in descending layer order.
        Win application = null;
        for (Win win : wins) {
            if (win.info.isFocused()) {
                return win;
            }
            if (application == null && win.info.getType() == AccessibilityWindowInfo.TYPE_APPLICATION) {
                application = win;
            }
        }
        return application;
    }

    /** Pre-order walk; returns true when a cap stopped it. */
    private static boolean walk(AccessibilityNodeInfo node, int windowIndex, Rect clip, int depth, int maxNodes,
                                int[] counters, JSONArray out, int parent, JSONArray parents,
                                JSONArray scrollable) throws Exception {
        if (node == null) {
            return false;
        }
        if (depth > MAX_DEPTH || counters[0] >= MAX_VISITED || counters[1] >= maxNodes) {
            return true;
        }
        int number = counters[0]++;
        parents.put(parent);
        if (node.isScrollable()) {
            scrollable.put(number);
        }
        if (node.isVisibleToUser()) {
            Rect bounds = new Rect();
            node.getBoundsInScreen(bounds);
            if (clip == null || bounds.intersect(clip)) {
                if (!bounds.isEmpty()) {
                    JSONObject nj = emit(node, bounds, windowIndex);
                    if (nj != null) {
                        nj.put("i", number);
                        out.put(nj);
                        counters[1]++;
                    }
                }
            }
        }
        int count = node.getChildCount();
        for (int i = 0; i < count; i++) {
            AccessibilityNodeInfo child;
            try {
                child = node.getChild(i);
            } catch (Throwable ignored) {
                continue;
            }
            if (walk(child, windowIndex, clip, depth + 1, maxNodes, counters, out, number, parents, scrollable)) {
                return true;
            }
        }
        return false;
    }

    private static JSONObject emit(AccessibilityNodeInfo node, Rect bounds, int windowIndex) throws Exception {
        String text = str(node.getText());
        String desc = str(node.getContentDescription());
        String cls = str(node.getClassName());
        boolean clickable = node.isClickable();
        boolean longClickable = node.isLongClickable();
        boolean checkable = node.isCheckable();
        boolean editable = node.isEditable();
        if (!(clickable || longClickable || checkable || editable) && text.isEmpty() && desc.isEmpty()) {
            return null;
        }
        JSONObject nj = new JSONObject();
        nj.put("text", text);
        nj.put("desc", desc);
        nj.put("id", str(node.getViewIdResourceName()));
        nj.put("cls", cls);
        nj.put("click", clickable);
        nj.put("long", longClickable);
        nj.put("check", checkable);
        nj.put("edit", editable);
        if (!node.isEnabled()) {
            nj.put("enabled", false);
        }
        if (node.isChecked()) {
            nj.put("checked", true);
        }
        if (node.isSelected()) {
            nj.put("selected", true);
        }
        nj.put("bounds", rect(bounds));
        nj.put("w", windowIndex);
        return nj;
    }

    // ------------------------------------------------------------------ small helpers

    private static String windowType(int type) {
        switch (type) {
            case AccessibilityWindowInfo.TYPE_APPLICATION: return "application";
            case AccessibilityWindowInfo.TYPE_INPUT_METHOD: return "input_method";
            case AccessibilityWindowInfo.TYPE_SYSTEM: return "system";
            case AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY: return "accessibility_overlay";
            case AccessibilityWindowInfo.TYPE_SPLIT_SCREEN_DIVIDER: return "split_screen_divider";
            default: return "type_" + type;
        }
    }

    private static JSONArray rect(Rect r) {
        JSONArray a = new JSONArray();
        a.put(r.left);
        a.put(r.top);
        a.put(r.right);
        a.put(r.bottom);
        return a;
    }

    private static String str(CharSequence value) {
        return value == null ? "" : value.toString();
    }

    private static String describe(Throwable t) {
        Throwable cur = t;
        while (cur instanceof InvocationTargetException && cur.getCause() != null) {
            cur = cur.getCause();
        }
        String message = cur.getMessage();
        String text = cur.getClass().getName() + (message == null ? "" : ": " + message);
        return text.length() > 300 ? text.substring(0, 300) : text;
    }

    static JSONObject error(String kind, String message) {
        JSONObject o = new JSONObject();
        try {
            o.put("ok", false);
            o.put("error", kind);
            o.put("message", message);
        } catch (Exception ignored) { }
        return o;
    }
}

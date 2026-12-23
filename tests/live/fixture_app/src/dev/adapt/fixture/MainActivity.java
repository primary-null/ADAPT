package dev.adapt.fixture;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.text.Editable;
import android.text.TextWatcher;
import android.util.Log;
import android.view.Choreographer;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.TextView;

import java.util.List;

/**
 * The screen ADAPT's live suite drives. Plain framework views only, with stable ids:
 * input, echo, counter_button, clear_button, counter, busy_toggle, busy_text, link_text, row_1..row_5.
 */
public final class MainActivity extends Activity {
    static final String TAG = "AdaptFixture";

    private TextView echo;
    private TextView counter;
    private TextView busyText;
    private TextView linkText;
    private Button busyToggle;
    private Choreographer.FrameCallback busyCallback;
    private int count;
    private long frames;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.main);
        Log.i(TAG, "created");

        final EditText input = (EditText) findViewById(R.id.input);
        echo = (TextView) findViewById(R.id.echo);
        counter = (TextView) findViewById(R.id.counter);
        busyText = (TextView) findViewById(R.id.busy_text);
        linkText = (TextView) findViewById(R.id.link_text);
        busyToggle = (Button) findViewById(R.id.busy_toggle);

        // Mirror the field exactly: no trimming, no formatting.
        input.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int start, int count, int after) { }
            @Override public void onTextChanged(CharSequence s, int start, int before, int count) { }
            @Override public void afterTextChanged(Editable s) {
                echo.setText(s.toString());
            }
        });

        findViewById(R.id.counter_button).setOnClickListener(new View.OnClickListener() {
            @Override public void onClick(View v) {
                count++;
                counter.setText("Count: " + count);
                Log.i(TAG, "tap count=" + count);
            }
        });

        findViewById(R.id.clear_button).setOnClickListener(new View.OnClickListener() {
            @Override public void onClick(View v) {
                input.setText("");
                Log.i(TAG, "clear");
            }
        });

        busyToggle.setOnClickListener(new View.OnClickListener() {
            @Override public void onClick(View v) {
                setBusy(busyCallback == null);
            }
        });

        int[] rows = {R.id.row_1, R.id.row_2, R.id.row_3, R.id.row_4, R.id.row_5};
        for (int id : rows) {
            final TextView row = (TextView) findViewById(id);
            row.setOnClickListener(new View.OnClickListener() {
                @Override public void onClick(View v) {
                    Log.i(TAG, "row " + row.getText());
                }
            });
        }

        handleLink(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleLink(intent);
    }

    @Override
    protected void onDestroy() {
        setBusy(false);
        super.onDestroy();
    }

    private void handleLink(Intent intent) {
        if (intent == null || !Intent.ACTION_VIEW.equals(intent.getAction())) {
            return;
        }
        Uri data = intent.getData();
        if (data == null) {
            return;
        }
        List<String> segments = data.getPathSegments();
        String word = segments.isEmpty() ? "" : segments.get(0);
        linkText.setText(word);
        Log.i(TAG, "link " + word);
    }

    /**
     * Busy mode changes a TextView on every frame, so the window never goes idle and
     * `uiautomator dump` reports "could not get idle state". It uses a Choreographer frame
     * callback, not an animator, so it keeps running when the phone's animator scale is 0.
     */
    private void setBusy(boolean on) {
        if (on && busyCallback == null) {
            busyCallback = new Choreographer.FrameCallback() {
                @Override public void doFrame(long frameTimeNanos) {
                    if (busyCallback != this) {
                        return;
                    }
                    frames++;
                    busyText.setText("Frame " + frames);
                    busyText.setRotation((frames * 6) % 360);
                    Choreographer.getInstance().postFrameCallback(this);
                }
            };
            Choreographer.getInstance().postFrameCallback(busyCallback);
            busyToggle.setText("Busy: on");
            Log.i(TAG, "busy on");
        } else if (!on && busyCallback != null) {
            Choreographer.getInstance().removeFrameCallback(busyCallback);
            busyCallback = null;
            busyText.setText("");
            busyText.setRotation(0f);
            busyToggle.setText("Busy: off");
            Log.i(TAG, "busy off");
        }
    }
}

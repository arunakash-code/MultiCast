package com.multicast.app;

import android.Manifest;
import android.app.Activity;
import android.app.UiModeManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.content.res.Configuration;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.StateListDrawable;
import android.media.projection.MediaProjectionManager;
import android.os.Build;
import android.os.Bundle;
import android.text.InputType;
import android.text.SpannableString;
import android.text.Spanned;
import android.text.style.ForegroundColorSpan;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.AdapterView;
import android.widget.ArrayAdapter;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.GridLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.Spinner;
import android.widget.TextView;

import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

/**
 * MultiCast home screen. Built in code (no XML) so it can re-arrange itself:
 * one column on phones in portrait, two columns on wide screens, tablets and TVs.
 * Pick any number of screens: this phone's screen is encoded once and sent to all of them.
 */
public class MainActivity extends Activity implements CastService.Listener {

    private static final int REQ_CAPTURE = 41, REQ_PERMS = 42;

    // palette
    static final int BG_TOP = 0xFF0A0F1F, BG_BOTTOM = 0xFF241047, CARD = 0xFF151B34, CARD2 = 0xFF1E2650,
            FIELD = 0xFF232C5A, BORDER = 0xFF2E3A74, FG = 0xFFEEF2FF, MUTED = 0xFF9AA4D4,
            YELLOW = 0xFFFFD60A, ORANGE = 0xFFFB923C, PINK = 0xFFF472B6, PURPLE = 0xFFA78BFA,
            CYAN = 0xFF22D3EE, GREEN = 0xFF34D399, RED = 0xFFF87171;

    // name, detail, resolution index, fps index, codec index, Mbps, colour
    private static final Object[][] PRESETS = {
            {"Maximum", "Native · 60 fps · 40 Mbps", 0, 1, 0, 40, ORANGE},
            {"High", "1080p · 60 fps · 20 Mbps", 3, 1, 0, 20, YELLOW},
            {"Balanced", "1080p · 30 fps · 10 Mbps", 3, 0, 1, 10, CYAN},
            {"Data saver", "720p · 30 fps · 5 Mbps", 4, 0, 1, 5, GREEN},
            {"Custom", "your own settings", -1, -1, -1, -1, PURPLE},
    };
    private static final String[] RES = {"Native (phone screen)", "2160p (4K)", "1440p", "1080p", "720p"};
    private static final int[] RES_BOX = {0, 2160, 1440, 1080, 720};
    private static final String[] FPS = {"30 fps", "60 fps"};
    private static final String[] CODEC = {"HEVC (H.265) – best quality", "H.264 – most compatible"};

    private SharedPreferences prefs;
    private final List<Discovery.Device> devices = new ArrayList<>();
    private final Set<String> picked = new LinkedHashSet<>();
    private LinearLayout deviceList;
    private EditText ipField;
    private Spinner resSp, fpsSp, codecSp;
    private SeekBar bitrateBar;
    private TextView bitrateLbl, statusLbl, searchLbl;
    private CheckBox audioCb, muteCb;
    private TextView castBtn, addBtn;
    private final List<View> chips = new ArrayList<>();
    private int preset;
    private boolean applyingPreset, searching;
    private List<Discovery.Device> pendingTargets = new ArrayList<>();
    private boolean castRunning;
    private String castText = "";

    public static boolean isTv(Context c) {
        UiModeManager m = (UiModeManager) c.getSystemService(UI_MODE_SERVICE);
        return m != null && m.getCurrentModeType() == Configuration.UI_MODE_TYPE_TELEVISION;
    }

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        prefs = getSharedPreferences("multicast", MODE_PRIVATE);
        for (String h : prefs.getString("picked", "").split(",")) if (!h.isEmpty()) picked.add(h);
        if (Build.VERSION.SDK_INT >= 21) {
            getWindow().setStatusBarColor(BG_TOP);
            getWindow().setNavigationBarColor(BG_BOTTOM);
        }
        buildUi();
        if (b == null && isTv(this) && prefs.getBoolean("tvAutoReceive", true)) {
            startActivity(new Intent(this, ReceiverActivity.class));   // a TV opens straight into Receive mode
        }
        search();
    }

    @Override protected void onResume() { super.onResume(); CastService.setListener(this); }
    @Override protected void onPause() { saveSettings(); CastService.setListener(null); super.onPause(); }

    @Override
    public void onConfigurationChanged(Configuration c) {
        super.onConfigurationChanged(c);
        saveSettings();          // rotation / window resize: rebuild the layout for the new width
        buildUi();
        showDevices(new ArrayList<>(devices));
        onCastState(castRunning, castText);
    }

    // ------------------------------------------------------------------ small UI helpers

    private int dp(float v) {
        return (int) TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics());
    }

    private TextView text(CharSequence s, float sp, boolean bold, int color) {
        TextView t = new TextView(this);
        t.setText(s);
        t.setTextSize(sp);
        t.setTextColor(color);
        if (bold) t.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
        return t;
    }

    private static GradientDrawable round(int color, float radius) {
        GradientDrawable g = new GradientDrawable();
        g.setColor(color);
        g.setCornerRadius(radius);
        return g;
    }

    private static GradientDrawable gradient(float radius, GradientDrawable.Orientation o, int... colors) {
        GradientDrawable g = new GradientDrawable(o, colors);
        g.setCornerRadius(radius);
        return g;
    }

    /** Background that shows a yellow outline when focused with a TV remote. */
    private Drawable focusable(Drawable normal, float radius) {
        GradientDrawable ring = new GradientDrawable();
        ring.setColor(Color.TRANSPARENT);
        ring.setCornerRadius(radius);
        ring.setStroke(dp(3), Color.WHITE);
        android.graphics.drawable.LayerDrawable focused =
                new android.graphics.drawable.LayerDrawable(new Drawable[]{normal.getConstantState() != null
                        ? normal.getConstantState().newDrawable().mutate() : normal, ring});
        StateListDrawable s = new StateListDrawable();
        s.addState(new int[]{android.R.attr.state_focused}, focused);
        s.addState(new int[]{android.R.attr.state_pressed}, focused);
        s.addState(new int[]{}, normal);
        return s;
    }

    private LinearLayout.LayoutParams lp(int w, int h, int top) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(w, h);
        p.topMargin = top;
        return p;
    }

    private static final int MATCH = ViewGroup.LayoutParams.MATCH_PARENT, WRAP = ViewGroup.LayoutParams.WRAP_CONTENT;

    private LinearLayout card(LinearLayout parent, String icon, String title, int accent) {
        LinearLayout outer = new LinearLayout(this);
        outer.setOrientation(LinearLayout.VERTICAL);
        GradientDrawable bg = round(CARD, dp(18));
        bg.setStroke(dp(1), BORDER);
        outer.setBackground(bg);
        outer.setClipToOutline(true);
        View stripe = new View(this);
        stripe.setBackground(gradient(0, GradientDrawable.Orientation.LEFT_RIGHT, accent, accent & 0x00FFFFFF | 0x33000000));
        outer.addView(stripe, new LinearLayout.LayoutParams(MATCH, dp(4)));
        LinearLayout c = new LinearLayout(this);
        c.setOrientation(LinearLayout.VERTICAL);
        c.setPadding(dp(16), dp(12), dp(16), dp(16));
        outer.addView(c);
        c.addView(text(icon + "  " + title, 17, true, accent));
        parent.addView(outer, lp(MATCH, WRAP, dp(14)));
        return c;
    }

    private TextView button(String label, int c1, int c2, int textColor) {
        TextView b = text(label, 17, true, textColor);
        b.setGravity(Gravity.CENTER);
        b.setPadding(dp(14), dp(14), dp(14), dp(14));
        b.setFocusable(true);
        b.setClickable(true);
        b.setBackground(focusable(gradient(dp(14), GradientDrawable.Orientation.LEFT_RIGHT, c1, c2), dp(14)));
        return b;
    }

    private Spinner spinner(ViewGroup parent, String label, String[] items) {
        TextView l = text(label, 13, false, MUTED);
        l.setPadding(dp(2), dp(10), 0, dp(4));
        parent.addView(l);
        Spinner s = new Spinner(this);
        ArrayAdapter<String> a = new ArrayAdapter<String>(this, android.R.layout.simple_spinner_item, items) {
            @Override public View getView(int pos, View v, ViewGroup p) { return style(super.getView(pos, v, p), false); }
            @Override public View getDropDownView(int pos, View v, ViewGroup p) { return style(super.getDropDownView(pos, v, p), true); }
            private View style(View v, boolean drop) {
                TextView t = (TextView) v;
                t.setTextColor(FG);
                t.setTextSize(15);
                t.setPadding(dp(12), dp(drop ? 14 : 10), dp(12), dp(drop ? 14 : 10));
                if (drop) t.setBackgroundColor(CARD2);
                return t;
            }
        };
        a.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item);
        s.setAdapter(a);
        s.setBackground(focusable(round(FIELD, dp(10)), dp(10)));
        s.setPopupBackgroundDrawable(round(CARD2, dp(10)));
        parent.addView(s, new LinearLayout.LayoutParams(MATCH, WRAP));
        return s;
    }

    private CheckBox check(String label, boolean on) {
        CheckBox c = new CheckBox(this);
        c.setText(label);
        c.setTextColor(FG);
        c.setTextSize(15);
        c.setChecked(on);
        c.setPadding(dp(6), dp(8), 0, dp(8));
        if (Build.VERSION.SDK_INT >= 21) c.setButtonTintList(ColorStateList.valueOf(YELLOW));
        return c;
    }

    // ------------------------------------------------------------------ layout

    private void buildUi() {
        int widthDp = getResources().getConfiguration().screenWidthDp;
        boolean wide = widthDp >= 720;
        int pad = dp(wide ? 28 : 16);

        ScrollView sv = new ScrollView(this);
        sv.setFillViewport(true);
        sv.setBackground(gradient(0, GradientDrawable.Orientation.TOP_BOTTOM, BG_TOP, BG_BOTTOM));
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(pad, pad, pad, dp(28));
        sv.addView(root);

        root.addView(header(wide));

        LinearLayout left, right;
        if (wide) {   // two columns: devices + action on the left, quality on the right
            LinearLayout cols = new LinearLayout(this);
            cols.setOrientation(LinearLayout.HORIZONTAL);
            left = new LinearLayout(this);
            left.setOrientation(LinearLayout.VERTICAL);
            right = new LinearLayout(this);
            right.setOrientation(LinearLayout.VERTICAL);
            LinearLayout.LayoutParams lpl = new LinearLayout.LayoutParams(0, WRAP, 5);
            lpl.rightMargin = dp(10);
            LinearLayout.LayoutParams lpr = new LinearLayout.LayoutParams(0, WRAP, 6);
            lpr.leftMargin = dp(10);
            cols.addView(left, lpl);
            cols.addView(right, lpr);
            root.addView(cols);
        } else {
            left = root;
            right = root;
        }

        buildDevices(left);
        if (wide) buildAction(left);
        buildQuality(right);
        if (!wide) buildAction(root);
        buildReceive(wide ? left : root);

        setContentView(sv);
    }

    private View header(boolean wide) {
        LinearLayout h = new LinearLayout(this);
        h.setOrientation(LinearLayout.HORIZONTAL);
        h.setGravity(Gravity.CENTER_VERTICAL);
        h.setPadding(dp(14), dp(14), dp(18), dp(14));
        h.setBackground(gradient(dp(20), GradientDrawable.Orientation.TL_BR, 0xFF067AB8, 0xFF7C3AED, 0xFFDB2777));
        ImageView logo = new ImageView(this);
        logo.setImageResource(R.drawable.ic_launcher);
        logo.setBackground(round(0x33000000, dp(16)));
        logo.setClipToOutline(true);
        h.addView(logo, new LinearLayout.LayoutParams(dp(wide ? 72 : 60), dp(wide ? 72 : 60)));
        LinearLayout t = new LinearLayout(this);
        t.setOrientation(LinearLayout.VERTICAL);
        t.setPadding(dp(14), 0, 0, 0);
        SpannableString name = new SpannableString("MultiCast");
        name.setSpan(new ForegroundColorSpan(YELLOW), 5, 9, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
        TextView title = text(name, wide ? 32 : 28, true, Color.WHITE);
        title.setTypeface(Typeface.create("sans-serif-black", Typeface.BOLD));
        t.addView(title);
        t.addView(text("Share this screen with many TVs, phones and PCs at once — with sound", 13, false, 0xFFE0F2FE));
        h.addView(t, new LinearLayout.LayoutParams(0, WRAP, 1));
        return h;
    }

    private void buildDevices(LinearLayout parent) {
        LinearLayout dc = card(parent, "📡", "Cast this screen to…  (pick one or more)", CYAN);
        searchLbl = text("Searching…", 14, false, MUTED);
        searchLbl.setPadding(0, dp(6), 0, dp(4));
        dc.addView(searchLbl);
        deviceList = new LinearLayout(this);
        deviceList.setOrientation(LinearLayout.VERTICAL);
        dc.addView(deviceList);
        TextView again = button("⟳  Search again", CARD2, CARD2, CYAN);
        again.setTextSize(15);
        again.setOnClickListener(v -> search());
        dc.addView(again, lp(MATCH, WRAP, dp(10)));
        TextView ipl = text("Or type more IP addresses (comma separated)", 13, false, MUTED);
        ipl.setPadding(dp(2), dp(12), 0, dp(4));
        dc.addView(ipl);
        ipField = new EditText(this);
        ipField.setHint("e.g. 192.168.1.20, 192.168.1.21");
        ipField.setTextColor(FG);
        ipField.setHintTextColor(0xFF5C6699);
        ipField.setSingleLine(true);
        ipField.setPadding(dp(12), dp(10), dp(12), dp(10));
        ipField.setBackground(focusable(round(FIELD, dp(10)), dp(10)));
        ipField.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        ipField.setText(prefs.getString("ip", ""));
        ipField.addTextChangedListener(new android.text.TextWatcher() {
            @Override public void beforeTextChanged(CharSequence c, int a, int b, int d) {}
            @Override public void onTextChanged(CharSequence c, int a, int b, int d) {}
            @Override public void afterTextChanged(android.text.Editable e) { paintDevices(); }
        });
        dc.addView(ipField, new LinearLayout.LayoutParams(MATCH, WRAP));
    }

    private void buildQuality(LinearLayout parent) {
        LinearLayout qc = card(parent, "✨", "Quality", PINK);
        int widthDp = getResources().getConfiguration().screenWidthDp;
        GridLayout grid = new GridLayout(this);
        int cols = widthDp >= 720 ? 3 : widthDp >= 480 ? 3 : 2;
        grid.setColumnCount(cols);
        grid.setUseDefaultMargins(false);
        chips.clear();
        for (int i = 0; i < PRESETS.length; i++) {
            final int idx = i;
            LinearLayout chip = new LinearLayout(this);
            chip.setOrientation(LinearLayout.VERTICAL);
            chip.setPadding(dp(12), dp(10), dp(10), dp(10));
            chip.setFocusable(true);
            chip.setClickable(true);
            chip.addView(text((String) PRESETS[i][0], 15, true, (int) PRESETS[i][6]));
            chip.addView(text((String) PRESETS[i][1], 12, false, MUTED));
            chip.setOnClickListener(v -> { if ((int) PRESETS[idx][2] >= 0) applyPreset(idx); });
            GridLayout.LayoutParams p = new GridLayout.LayoutParams(GridLayout.spec(GridLayout.UNDEFINED),
                    GridLayout.spec(GridLayout.UNDEFINED, 1f));
            p.width = 0;
            p.setMargins(dp(3), dp(3), dp(3), dp(3));
            grid.addView(chip, p);
            chips.add(chip);
        }
        qc.addView(grid, lp(MATCH, WRAP, dp(8)));

        boolean wideFields = widthDp >= 480;
        LinearLayout fields = new LinearLayout(this);
        fields.setOrientation(wideFields ? LinearLayout.HORIZONTAL : LinearLayout.VERTICAL);
        LinearLayout f1 = new LinearLayout(this), f2 = new LinearLayout(this);
        f1.setOrientation(LinearLayout.VERTICAL);
        f2.setOrientation(LinearLayout.VERTICAL);
        if (wideFields) {
            LinearLayout.LayoutParams a = new LinearLayout.LayoutParams(0, WRAP, 1);
            a.rightMargin = dp(6);
            LinearLayout.LayoutParams b = new LinearLayout.LayoutParams(0, WRAP, 1);
            b.leftMargin = dp(6);
            fields.addView(f1, a);
            fields.addView(f2, b);
        } else {
            fields.addView(f1, new LinearLayout.LayoutParams(MATCH, WRAP));
            fields.addView(f2, new LinearLayout.LayoutParams(MATCH, WRAP));
        }
        resSp = spinner(f1, "Resolution", RES);
        fpsSp = spinner(f2, "Frame rate", FPS);
        codecSp = spinner(wideFields ? f1 : f2, "Video codec", CODEC);
        LinearLayout brBox = wideFields ? f2 : f2;
        bitrateLbl = text("", 13, false, MUTED);
        bitrateLbl.setPadding(dp(2), dp(10), 0, dp(4));
        brBox.addView(bitrateLbl);
        bitrateBar = new SeekBar(this);
        bitrateBar.setMax(78);   // 2..80 Mbps
        bitrateBar.setPadding(dp(14), dp(12), dp(14), dp(12));
        if (Build.VERSION.SDK_INT >= 21) {
            bitrateBar.setProgressTintList(ColorStateList.valueOf(YELLOW));
            bitrateBar.setThumbTintList(ColorStateList.valueOf(ORANGE));
            bitrateBar.setProgressBackgroundTintList(ColorStateList.valueOf(FIELD));
        }
        brBox.addView(bitrateBar, new LinearLayout.LayoutParams(MATCH, WRAP));
        qc.addView(fields, new LinearLayout.LayoutParams(MATCH, WRAP));

        audioCb = check(Build.VERSION.SDK_INT >= 29 ? "Send sound (from apps that allow it)"
                : "Sound needs Android 10 or newer", Build.VERSION.SDK_INT >= 29 && prefs.getBoolean("audio", true));
        audioCb.setEnabled(Build.VERSION.SDK_INT >= 29);
        qc.addView(audioCb, lp(MATCH, WRAP, dp(8)));
        muteCb = check("Play sound only on the other screens (mute this phone while casting)", prefs.getBoolean("muteLocal", true));
        muteCb.setEnabled(audioCb.isChecked());
        audioCb.setOnCheckedChangeListener((b, on) -> muteCb.setEnabled(on));
        qc.addView(muteCb);

        resSp.setSelection(prefs.getInt("res", 3));
        fpsSp.setSelection(prefs.getInt("fps", 1));
        codecSp.setSelection(prefs.getInt("codec", 0));
        bitrateBar.setProgress(prefs.getInt("mbps", 20) - 2);
        preset = Math.min(prefs.getInt("preset", 1), PRESETS.length - 1);
        paintChips();
        updateBitrateLabel();

        AdapterView.OnItemSelectedListener custom = new AdapterView.OnItemSelectedListener() {
            @Override public void onItemSelected(AdapterView<?> p, View v, int pos, long id) { matchPreset(); }
            @Override public void onNothingSelected(AdapterView<?> p) {}
        };
        resSp.setOnItemSelectedListener(custom);
        fpsSp.setOnItemSelectedListener(custom);
        codecSp.setOnItemSelectedListener(custom);
        bitrateBar.setOnSeekBarChangeListener(new SeekBar.OnSeekBarChangeListener() {
            @Override public void onProgressChanged(SeekBar s, int p, boolean user) { updateBitrateLabel(); if (user) matchPreset(); }
            @Override public void onStartTrackingTouch(SeekBar s) {}
            @Override public void onStopTrackingTouch(SeekBar s) {}
        });
    }

    private void buildAction(LinearLayout parent) {
        castBtn = button("⚡  Start casting", YELLOW, ORANGE, BG_TOP);
        castBtn.setTextSize(20);
        parent.addView(castBtn, lp(MATCH, dp(64), dp(18)));
        castBtn.setOnClickListener(v -> {
            if (CastService.isRunning()) startService(new Intent(this, CastService.class).setAction(CastService.ACTION_STOP));
            else startCast();
        });
        addBtn = button("＋  Add the picked screens", CARD2, CARD2, CYAN);
        addBtn.setTextSize(16);
        addBtn.setVisibility(View.GONE);
        addBtn.setOnClickListener(v -> addScreens());
        parent.addView(addBtn, lp(MATCH, WRAP, dp(10)));
        statusLbl = text("", 15, false, FG);
        statusLbl.setPadding(dp(14), dp(12), dp(14), dp(12));
        statusLbl.setGravity(Gravity.CENTER_HORIZONTAL);
        statusLbl.setBackground(round(0x22FFFFFF, dp(12)));
        statusLbl.setVisibility(View.GONE);
        parent.addView(statusLbl, lp(MATCH, WRAP, dp(10)));
    }

    private void buildReceive(LinearLayout parent) {
        LinearLayout rc = card(parent, "📺", "Show another screen here", PURPLE);
        TextView d = text("Use this on a TV, tablet or phone. It waits for phones and PCs to cast to it: up to "
                + Protocol.MAX_STREAMS + " at once, side by side.", 14, false, MUTED);
        d.setPadding(0, dp(6), 0, 0);
        rc.addView(d);
        TextView recv = button("Receive on this device", PURPLE, PINK, BG_TOP);
        recv.setTextSize(16);
        recv.setOnClickListener(v -> startActivity(new Intent(this, ReceiverActivity.class)));
        rc.addView(recv, lp(MATCH, WRAP, dp(12)));
    }

    private void paintChips() {
        for (int i = 0; i < chips.size(); i++) {
            View chip = chips.get(i);
            int col = (int) PRESETS[i][6];
            boolean on = i == preset;
            GradientDrawable bg = round(on ? col : CARD2, dp(12));
            bg.setStroke(dp(on ? 0 : 1), on ? col : BORDER);
            chip.setBackground(focusable(bg, dp(12)));
            LinearLayout l = (LinearLayout) chip;
            ((TextView) l.getChildAt(0)).setTextColor(on ? BG_TOP : col);
            ((TextView) l.getChildAt(1)).setTextColor(on ? 0xCC0B1020 : MUTED);
        }
    }

    private void updateBitrateLabel() {
        bitrateLbl.setText("Video bitrate:  " + (bitrateBar.getProgress() + 2) + " Mbps");
    }

    private void applyPreset(int pos) {
        Object[] p = PRESETS[pos];
        preset = pos;
        paintChips();
        if ((int) p[2] < 0) return;
        applyingPreset = true;
        resSp.setSelection((int) p[2]);
        fpsSp.setSelection((int) p[3]);
        codecSp.setSelection((int) p[4]);
        bitrateBar.setProgress((int) p[5] - 2);
        updateBitrateLabel();
        resSp.post(() -> applyingPreset = false);
    }

    private void matchPreset() {
        if (applyingPreset) return;
        int found = PRESETS.length - 1;
        for (int i = 0; i < PRESETS.length - 1; i++) {
            Object[] p = PRESETS[i];
            if ((int) p[2] == resSp.getSelectedItemPosition() && (int) p[3] == fpsSp.getSelectedItemPosition()
                    && (int) p[4] == codecSp.getSelectedItemPosition() && (int) p[5] == bitrateBar.getProgress() + 2) {
                found = i;
                break;
            }
        }
        if (found != preset) {
            preset = found;
            paintChips();
        }
    }

    // ------------------------------------------------------------------ devices

    private void search() {
        if (searching) return;
        searching = true;
        searchLbl.setText("Searching your Wi-Fi for TVs, phones and PCs running MultiCast…");
        new Thread(() -> {
            List<Discovery.Device> found = Discovery.search(this, 2500);
            runOnUiThread(() -> { searching = false; showDevices(found); });
        }).start();
    }

    private void showDevices(List<Discovery.Device> found) {
        devices.clear();
        devices.addAll(found);
        deviceList.removeAllViews();
        for (int i = 0; i < devices.size(); i++) {
            Discovery.Device d = devices.get(i);
            LinearLayout row = new LinearLayout(this);
            row.setOrientation(LinearLayout.HORIZONTAL);
            row.setGravity(Gravity.CENTER_VERTICAL);
            row.setPadding(dp(12), dp(12), dp(12), dp(12));
            row.setFocusable(true);
            row.setClickable(true);
            row.addView(text(d.icon(), 24, false, FG));
            LinearLayout tx = new LinearLayout(this);
            tx.setOrientation(LinearLayout.VERTICAL);
            tx.setPadding(dp(12), 0, 0, 0);
            tx.addView(text(d.name, 16, true, FG));
            tx.addView(text(d.detail(), 12, false, MUTED));
            row.addView(tx, new LinearLayout.LayoutParams(0, WRAP, 1));
            TextView mark = text("", 18, true, BG_TOP);
            mark.setGravity(Gravity.CENTER);
            row.addView(mark, new LinearLayout.LayoutParams(dp(30), dp(30)));
            row.setOnClickListener(v -> {
                if (!picked.remove(d.host)) picked.add(d.host);
                paintDevices();
            });
            deviceList.addView(row, lp(MATCH, WRAP, dp(8)));
        }
        paintDevices();
        searchLbl.setText(devices.isEmpty()
                ? "Nothing found yet. Open MultiCast on the TV, phone or PC that should show this screen (it waits "
                  + "to receive), then Search again."
                : "Found " + devices.size() + " — tap each screen you want:");
    }

    private void paintDevices() {
        int n = 0;
        for (int i = 0; i < deviceList.getChildCount() && i < devices.size(); i++) {
            LinearLayout row = (LinearLayout) deviceList.getChildAt(i);
            boolean on = picked.contains(devices.get(i).host);
            if (on) n++;
            GradientDrawable bg = on ? gradient(dp(12), GradientDrawable.Orientation.LEFT_RIGHT, CYAN, 0xFF60A5FA)
                    : round(CARD2, dp(12));
            if (!on) bg.setStroke(dp(1), BORDER);
            row.setBackground(focusable(bg, dp(12)));
            LinearLayout tx = (LinearLayout) row.getChildAt(1);
            ((TextView) tx.getChildAt(0)).setTextColor(on ? BG_TOP : FG);
            ((TextView) tx.getChildAt(1)).setTextColor(on ? 0xCC0B1020 : MUTED);
            TextView mark = (TextView) row.getChildAt(2);
            mark.setText(on ? "✓" : "");
            GradientDrawable box = round(on ? 0xFFFFFFFF : 0x00000000, dp(8));
            box.setStroke(dp(2), on ? 0xFFFFFFFF : BORDER);
            mark.setBackground(box);
        }
        if (castBtn != null && !castRunning) {
            int typed = typedHosts().size();
            int total = n + typed;
            castBtn.setText(total > 1 ? "⚡  Cast to " + total + " screens" : "⚡  Start casting");
        }
    }

    private List<String> typedHosts() {
        List<String> out = new ArrayList<>();
        if (ipField == null) return out;
        for (String h : ipField.getText().toString().split("[,\\s]+")) if (!h.trim().isEmpty()) out.add(h.trim());
        return out;
    }

    /** Everything picked in the list plus any typed addresses. */
    private List<Discovery.Device> chosen() {
        List<Discovery.Device> out = new ArrayList<>();
        Set<String> seen = new LinkedHashSet<>();
        for (Discovery.Device d : devices) if (picked.contains(d.host) && seen.add(d.host)) out.add(d);
        for (String h : typedHosts())
            if (seen.add(h)) out.add(new Discovery.Device(h, h, Protocol.STREAM_PORT, "tv", "multicast", true, 0));
        return out;
    }

    // ------------------------------------------------------------------ casting

    private void saveSettings() {
        if (resSp == null) return;
        prefs.edit().putString("ip", ipField.getText().toString().trim())
                .putInt("res", resSp.getSelectedItemPosition()).putInt("fps", fpsSp.getSelectedItemPosition())
                .putInt("codec", codecSp.getSelectedItemPosition()).putInt("mbps", bitrateBar.getProgress() + 2)
                .putInt("preset", preset).putBoolean("audio", audioCb.isChecked())
                .putString("picked", String.join(",", picked))
                .putBoolean("muteLocal", muteCb.isChecked()).apply();
    }

    private void startCast() {
        List<Discovery.Device> targets = chosen();
        if (targets.isEmpty()) {
            setStatus("Pick at least one screen first (or type its IP address).");
            return;
        }
        saveSettings();
        pendingTargets = targets;
        List<String> need = new ArrayList<>();
        if (audioCb.isChecked() && Build.VERSION.SDK_INT >= 29
                && checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED)
            need.add(Manifest.permission.RECORD_AUDIO);
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED)
            need.add(Manifest.permission.POST_NOTIFICATIONS);
        if (!need.isEmpty() && Build.VERSION.SDK_INT >= 23) requestPermissions(need.toArray(new String[0]), REQ_PERMS);
        else askCapture();
    }

    /** While casting: send the same picture to the newly picked screens too. */
    private void addScreens() {
        List<Discovery.Device> more = new ArrayList<>();
        List<String> now = CastService.screens();
        for (Discovery.Device d : chosen()) if (!now.contains(d.name)) more.add(d);
        if (more.isEmpty()) {
            setStatus("Pick more screens in the list above first.");
            return;
        }
        Intent i = new Intent(this, CastService.class).setAction(CastService.ACTION_ADD);
        putTargets(i, more);
        startService(i);
    }

    private static void putTargets(Intent i, List<Discovery.Device> ts) {
        String[] hosts = new String[ts.size()], names = new String[ts.size()];
        int[] ports = new int[ts.size()];
        for (int k = 0; k < ts.size(); k++) {
            hosts[k] = ts.get(k).host;
            names[k] = ts.get(k).name;
            ports[k] = ts.get(k).port;
        }
        i.putExtra(CastService.EXTRA_HOSTS, hosts).putExtra(CastService.EXTRA_PORTS, ports)
         .putExtra(CastService.EXTRA_NAMES, names);
    }

    private void setStatus(String s) {
        statusLbl.setText(s);
        statusLbl.setVisibility(s == null || s.isEmpty() ? View.GONE : View.VISIBLE);
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        if (code == REQ_PERMS) askCapture();
    }

    private void askCapture() {
        MediaProjectionManager m = (MediaProjectionManager) getSystemService(MEDIA_PROJECTION_SERVICE);
        startActivityForResult(m.createScreenCaptureIntent(), REQ_CAPTURE);
    }

    @Override
    protected void onActivityResult(int req, int result, Intent data) {
        super.onActivityResult(req, result, data);
        if (req != REQ_CAPTURE) return;
        if (result != RESULT_OK || data == null || pendingTargets.isEmpty()) {
            setStatus("Screen sharing was not allowed.");
            return;
        }
        Intent i = new Intent(this, CastService.class)
                .putExtra(CastService.EXTRA_RESULT, result)
                .putExtra(CastService.EXTRA_DATA, data)
                .putExtra(CastService.EXTRA_BOX, RES_BOX[resSp.getSelectedItemPosition()])
                .putExtra(CastService.EXTRA_FPS, fpsSp.getSelectedItemPosition() == 1 ? 60 : 30)
                .putExtra(CastService.EXTRA_MBPS, bitrateBar.getProgress() + 2)
                .putExtra(CastService.EXTRA_HEVC, codecSp.getSelectedItemPosition() == 0 && allHevc(pendingTargets))
                .putExtra(CastService.EXTRA_AUDIO, audioCb.isChecked())
                .putExtra(CastService.EXTRA_MUTE, muteCb.isChecked());
        putTargets(i, pendingTargets);
        if (Build.VERSION.SDK_INT >= 26) startForegroundService(i);
        else startService(i);
    }

    private static boolean allHevc(List<Discovery.Device> ts) {
        for (Discovery.Device d : ts) if (!d.hevc) return false;   // one screen can't play HEVC: everyone gets H.264
        return true;
    }

    @Override
    public void onCastState(boolean running, String text) {
        runOnUiThread(() -> {
            castRunning = running;
            castText = text;
            castBtn.setText(running ? "■  Stop casting" : "⚡  Start casting");
            if (addBtn != null) addBtn.setVisibility(running ? View.VISIBLE : View.GONE);
            if (!running) paintDevices();
            castBtn.setTextColor(running ? Color.WHITE : BG_TOP);
            castBtn.setBackground(focusable(running
                    ? gradient(dp(14), GradientDrawable.Orientation.LEFT_RIGHT, 0xFFEF4444, 0xFFDB2777)
                    : gradient(dp(14), GradientDrawable.Orientation.LEFT_RIGHT, YELLOW, ORANGE), dp(14)));
            setStatus(text);
        });
    }
}

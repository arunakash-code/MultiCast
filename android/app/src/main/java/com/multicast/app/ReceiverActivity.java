package com.multicast.app;

import android.app.Activity;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioTrack;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.media.MediaFormat;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.text.SpannableString;
import android.text.SpannableStringBuilder;
import android.text.style.ForegroundColorSpan;
import android.text.style.RelativeSizeSpan;
import android.util.Log;
import android.util.TypedValue;
import android.view.GestureDetector;
import android.view.Gravity;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.WindowManager;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.DataInputStream;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.LinkedBlockingDeque;
import java.util.concurrent.TimeUnit;

/**
 * Full-screen receiver for TVs, tablets and phones. Shows up to 4 phones / PCs at once in a grid.
 * Sound comes from one of them at a time (the highlighted one). Tap / arrow keys pick it, double-tap / OK shows it
 * full screen, Back returns to the grid.
 */
public class ReceiverActivity extends Activity {

    private static final String TAG = "MultiCast";

    private FrameLayout root, grid;
    private TextView overlay;
    private LinearLayout panel;
    private final List<ServerSocket> servers = new ArrayList<>();
    private final CopyOnWriteArrayList<Session> sessions = new CopyOnWriteArrayList<>();
    private Discovery.Responder responder;
    private volatile boolean closing;
    private volatile Session audioSession, soloSession;
    private String deviceName;
    private float density;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON | WindowManager.LayoutParams.FLAG_FULLSCREEN);
        density = getResources().getDisplayMetrics().density;
        root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);
        grid = new FrameLayout(this);
        root.addView(grid, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
        buildWaitingPanel();
        setContentView(root);
        hideSystemUi();
        root.addOnLayoutChangeListener((v, l, t, r, bt, ol, ot, or, ob) -> { if (r - l != or - ol || bt - t != ob - ot) relayout(); });

        String n = null;
        try { n = Settings.Global.getString(getContentResolver(), "device_name"); } catch (Exception ignored) {}
        deviceName = (n == null || n.isEmpty()) ? Build.MANUFACTURER + " " + Build.MODEL : n;
        showWaiting(null);

        boolean tv = MainActivity.isTv(this);
        int fps4k = maxDecodeFps(MediaFormat.MIMETYPE_VIDEO_HEVC, 3840, 2160);
        int fps1440 = maxDecodeFps(MediaFormat.MIMETYPE_VIDEO_HEVC, 2560, 1440);
        Log.i(TAG, "decoder limits: 4K " + fps4k + " fps, 1440p " + fps1440 + " fps");
        boolean scPort = listen(Protocol.STREAM_PORT, true);
        boolean scToo = listen(Protocol.SC_STREAM_PORT, false);          // StormCast senders can cast here too
        responder = new Discovery.Responder(this, deviceName, tv ? "tv" : "phone", 3840, 2160,
                hasDecoder(MediaFormat.MIMETYPE_VIDEO_HEVC), fps4k, fps1440, sessions::size);
        responder.start(scToo);
        if (!scPort) showWaiting("Could not start receiving: is MultiCast already receiving in another window?");
    }

    // ------------------------------------------------------------------ waiting screen

    private void buildWaitingPanel() {
        float d = density;
        panel = new LinearLayout(this);
        panel.setOrientation(LinearLayout.VERTICAL);
        panel.setGravity(Gravity.CENTER);
        panel.setPadding((int) (32 * d), (int) (24 * d), (int) (32 * d), (int) (24 * d));
        panel.setBackground(new GradientDrawable(GradientDrawable.Orientation.TL_BR,
                new int[]{0xFF06263F, 0xFF2A1B5E, 0xFF5B1645}));
        ImageView logo = new ImageView(this);
        logo.setImageResource(R.drawable.ic_launcher);
        panel.addView(logo, new LinearLayout.LayoutParams((int) (120 * d), (int) (120 * d)));
        TextView title = new TextView(this);
        SpannableString nm = new SpannableString("MultiCast");
        nm.setSpan(new ForegroundColorSpan(MainActivity.YELLOW), 5, 9, 0);
        title.setText(nm);
        title.setTextColor(Color.WHITE);
        title.setGravity(Gravity.CENTER);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 40);
        title.setTypeface(Typeface.create("sans-serif-black", Typeface.BOLD));
        title.setPadding(0, (int) (10 * d), 0, (int) (6 * d));
        panel.addView(title);
        overlay = new TextView(this);
        overlay.setTextColor(0xFFE0F2FE);
        overlay.setTextSize(TypedValue.COMPLEX_UNIT_SP, 20);
        overlay.setGravity(Gravity.CENTER);
        overlay.setLineSpacing(0, 1.15f);
        panel.addView(overlay);
        root.addView(panel, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
    }

    private void hideSystemUi() {
        root.setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY | View.SYSTEM_UI_FLAG_LAYOUT_STABLE);
    }

    private void showWaiting(String note) {
        runOnUiThread(() -> {
            if (!sessions.isEmpty()) return;
            panel.setVisibility(View.VISIBLE);
            SpannableStringBuilder t = new SpannableStringBuilder();
            if (note != null) t.append(note).append("\n\n");
            t.append("📺  Ready to receive — up to " + Protocol.MAX_STREAMS + " screens at once\n\n");
            int a = t.length();
            t.append(deviceName);
            t.setSpan(new ForegroundColorSpan(MainActivity.YELLOW), a, t.length(), 0);
            t.setSpan(new RelativeSizeSpan(1.3f), a, t.length(), 0);
            t.append("\n").append(Discovery.localIp())
             .append("\n\nOn your phones or PCs, open MultiCast and choose this device.\nPress Back to close.");
            overlay.setText(t);
        });
    }

    // ------------------------------------------------------------------ codecs

    static int maxDecodeFps(String mime, int w, int h) {
        double best = 0;
        for (MediaCodecInfo ci : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
            if (ci.isEncoder()) continue;
            for (String t : ci.getSupportedTypes()) {
                if (!t.equalsIgnoreCase(mime)) continue;
                try {
                    MediaCodecInfo.VideoCapabilities vc = ci.getCapabilitiesForType(t).getVideoCapabilities();
                    if (vc != null && vc.isSizeSupported(w, h))
                        best = Math.max(best, vc.getSupportedFrameRatesFor(w, h).getUpper());
                } catch (Exception ignored) {}
            }
        }
        return (int) best;
    }

    static boolean hasDecoder(String mime) {
        for (MediaCodecInfo ci : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
            if (ci.isEncoder()) continue;
            for (String t : ci.getSupportedTypes()) if (t.equalsIgnoreCase(mime)) return true;
        }
        return false;
    }

    // ------------------------------------------------------------------ network

    private boolean listen(int port, boolean required) {
        try {
            ServerSocket s = new ServerSocket();
            s.setReuseAddress(true);
            s.bind(new InetSocketAddress(port));
            servers.add(s);
            new Thread(() -> acceptLoop(s), "multicast-accept-" + port).start();
            return true;
        } catch (Exception e) {
            if (required) Log.w(TAG, "listen " + port + " failed: " + e);
            return false;
        }
    }

    private void acceptLoop(ServerSocket server) {
        try {
            while (!closing) {
                Socket s = server.accept();
                if (sessions.size() >= Protocol.MAX_STREAMS) {   // full: say no politely by closing
                    try { s.close(); } catch (Exception ignored) {}
                    continue;
                }
                Session ses = new Session(s);
                sessions.add(ses);
                new Thread(ses, "multicast-session").start();
            }
        } catch (Exception e) {
            // closed
        }
    }

    // ------------------------------------------------------------------ grid

    /** Lays out every tile: a grid, or one tile full screen (the others shrink to a pixel and keep running). */
    private void relayout() {
        runOnUiThread(() -> {
            int W = root.getWidth(), H = root.getHeight();
            if (W == 0 || H == 0) return;
            List<Session> list = new ArrayList<>(sessions);
            panel.setVisibility(list.isEmpty() ? View.VISIBLE : View.GONE);
            Session solo = soloSession != null && list.contains(soloSession) ? soloSession : null;
            int n = list.size(), gap = list.size() > 1 && solo == null ? (int) (4 * density) : 0;
            int cols = 1, rows = 1;
            double best = -1;
            for (int c = 1; c <= Math.max(1, n); c++) {           // the column count that wastes least space
                int r = (n + c - 1) / c;
                double cw = (W - gap * (c - 1)) / (double) c, ch = (H - gap * (r - 1)) / (double) r;
                double vid = Math.min(cw, ch * 16 / 9) * Math.min(ch, cw * 9 / 16);
                if (vid > best) { best = vid; cols = c; rows = r; }
            }
            double cw = (W - gap * (cols - 1)) / (double) cols, ch = (H - gap * (rows - 1)) / (double) rows;
            for (int i = 0; i < n; i++) {
                Session s = list.get(i);
                if (s.tile == null) continue;
                int x, y, w, h;
                if (solo != null) {
                    if (s == solo) { x = 0; y = 0; w = W; h = H; } else { x = 0; y = 0; w = 1; h = 1; }
                } else {
                    int r = i / cols, c = i % cols;
                    int inRow = Math.min(cols, n - r * cols);                  // centre a short last row
                    double rowOff = (W - (inRow * cw + (inRow - 1) * gap)) / 2.0;
                    x = (int) (rowOff + c * (cw + gap));
                    y = (int) (r * (ch + gap));
                    w = (int) cw;
                    h = (int) ch;
                }
                FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(w, h);
                lp.leftMargin = x;
                lp.topMargin = y;
                s.tile.setLayoutParams(lp);
                s.fitVideo(w, h);
                s.paintTile(n > 1 && solo == null);
            }
            if (solo != null && solo.tile != null) solo.tile.bringToFront();
        });
    }

    private void setAudio(Session s) {
        Session old = audioSession;
        if (old == s) return;
        audioSession = s;
        if (old != null) old.stopAudio();
        if (s != null) s.startAudioIfReady();
        relayout();
    }

    private void toggleSolo(Session s) {
        soloSession = soloSession == s ? null : s;
        if (s != null) setAudio(s);
        relayout();
    }

    private void moveFocus(int step) {
        List<Session> list = new ArrayList<>(sessions);
        if (list.isEmpty()) return;
        int i = Math.max(0, list.indexOf(audioSession));
        Session next = list.get(((i + step) % list.size() + list.size()) % list.size());
        if (soloSession != null) soloSession = next;
        setAudio(next);
    }

    @Override
    public boolean onKeyDown(int code, KeyEvent e) {
        switch (code) {
            case KeyEvent.KEYCODE_DPAD_RIGHT: case KeyEvent.KEYCODE_DPAD_DOWN: moveFocus(1); return true;
            case KeyEvent.KEYCODE_DPAD_LEFT: case KeyEvent.KEYCODE_DPAD_UP: moveFocus(-1); return true;
            case KeyEvent.KEYCODE_DPAD_CENTER: case KeyEvent.KEYCODE_ENTER:
                if (audioSession != null) toggleSolo(audioSession);
                return true;
            case KeyEvent.KEYCODE_BACK:
                if (soloSession != null && sessions.size() > 1) { soloSession = null; relayout(); return true; }
                break;
            default: break;
        }
        return super.onKeyDown(code, e);
    }

    // ------------------------------------------------------------------ one incoming screen

    private final class Session implements Runnable, SurfaceHolder.Callback {
        private final Socket socket;
        private volatile boolean done;
        FrameLayout tile;
        private SurfaceView surface;
        private TextView label;
        private volatile SurfaceHolder holder;
        private final CountDownLatch surfaceReady = new CountDownLatch(1);
        private MediaCodec video, audioDec;
        private AudioTrack track;
        private Thread videoOut, audioOut, decodeThread;
        private String vmime, sender = "";
        private int fps = 60, vw, vh;
        private boolean needKey = true;
        private volatile byte[] asc;
        private volatile int arate, ach;
        private final LinkedBlockingDeque<Object[]> vq = new LinkedBlockingDeque<>();
        private int statIn, statDec, statDrop;
        private final Object audioLock = new Object();

        Session(Socket s) { socket = s; }

        @Override public void surfaceCreated(SurfaceHolder h) { holder = h; surfaceReady.countDown(); }
        @Override public void surfaceChanged(SurfaceHolder h, int f, int w, int ht) { holder = h; }
        @Override public void surfaceDestroyed(SurfaceHolder h) { holder = null; }

        void createTile() {
            CountDownLatch made = new CountDownLatch(1);
            runOnUiThread(() -> {
                tile = new FrameLayout(ReceiverActivity.this);
                surface = new SurfaceView(ReceiverActivity.this);
                surface.getHolder().addCallback(this);
                tile.addView(surface, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT,
                        FrameLayout.LayoutParams.MATCH_PARENT, Gravity.CENTER));
                label = new TextView(ReceiverActivity.this);
                label.setTextColor(Color.WHITE);
                label.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
                label.setPadding((int) (10 * density), (int) (4 * density), (int) (10 * density), (int) (4 * density));
                GradientDrawable lb = new GradientDrawable();
                lb.setColor(0x99000000);
                lb.setCornerRadius(12 * density);
                label.setBackground(lb);
                FrameLayout.LayoutParams llp = new FrameLayout.LayoutParams(FrameLayout.LayoutParams.WRAP_CONTENT,
                        FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM | Gravity.START);
                llp.setMargins((int) (8 * density), 0, 0, (int) (8 * density));
                tile.addView(label, llp);
                GestureDetector gd = new GestureDetector(ReceiverActivity.this, new GestureDetector.SimpleOnGestureListener() {
                    @Override public boolean onDown(MotionEvent e) { return true; }
                    @Override public boolean onSingleTapConfirmed(MotionEvent e) { setAudio(Session.this); return true; }
                    @Override public boolean onDoubleTap(MotionEvent e) { toggleSolo(Session.this); return true; }
                });
                tile.setOnTouchListener((v, ev) -> gd.onTouchEvent(ev));
                grid.addView(tile, new FrameLayout.LayoutParams(1, 1));
                made.countDown();
            });
            try { made.await(3, TimeUnit.SECONDS); } catch (InterruptedException ignored) {}
            if (audioSession == null) audioSession = this;
            relayout();
        }

        /** Keeps the video's shape inside its tile. Runs on the UI thread. */
        void fitVideo(int tw, int th) {
            if (surface == null) return;
            int w = vw, h = vh;
            FrameLayout.LayoutParams lp;
            if (w <= 0 || h <= 0 || tw <= 1) {
                lp = new FrameLayout.LayoutParams(Math.max(1, tw), Math.max(1, th), Gravity.CENTER);
            } else {
                double s = Math.min((double) tw / w, (double) th / h);
                lp = new FrameLayout.LayoutParams(Math.max(1, (int) (w * s)), Math.max(1, (int) (h * s)), Gravity.CENTER);
            }
            surface.setLayoutParams(lp);
        }

        /** Highlights the tile whose sound is playing. Runs on the UI thread. */
        void paintTile(boolean showLabels) {
            if (tile == null) return;
            boolean on = audioSession == this;
            GradientDrawable border = new GradientDrawable();
            border.setColor(Color.BLACK);
            if (showLabels) border.setStroke((int) (3 * density), on ? MainActivity.CYAN : 0xFF1D2550);
            tile.setBackground(border);
            label.setText((on ? "🔊 " : "") + (sender.isEmpty() ? "Connecting…" : sender));
            label.setVisibility(showLabels || vw == 0 ? View.VISIBLE : View.GONE);
        }

        void close() {
            done = true;
            try { socket.close(); } catch (Exception ignored) {}
        }

        @Override public void run() {
            try {
                socket.setTcpNoDelay(true);
                DataInputStream in = new DataInputStream(new BufferedInputStream(socket.getInputStream(), 1 << 20));
                JSONObject hdr = new JSONObject(Protocol.readHeader(in));
                sender = hdr.optString("name", "device");
                fps = Math.max(1, hdr.optInt("fps", 60));
                vmime = "hevc".equals(hdr.optString("codec")) ? MediaFormat.MIMETYPE_VIDEO_HEVC : MediaFormat.MIMETYPE_VIDEO_AVC;
                createTile();
                surfaceReady.await(5, TimeUnit.SECONDS);
                byte[] buf = new byte[1 << 20];
                decodeThread = new Thread(this::decodeLoop, "multicast-decode");
                decodeThread.start();
                while (!done) {
                    int type = in.readUnsignedByte();
                    int flags = in.readUnsignedByte();
                    long pts = in.readLong();
                    int len = in.readInt();
                    if (len < 0 || len > 64 << 20) throw new Exception("bad packet");
                    if (buf.length < len) buf = new byte[len + (len >> 2)];
                    in.readFully(buf, 0, len);
                    switch (type) {
                        case Protocol.VIDEO_CONFIG: vq.clear(); synchronized (this) { onVideoConfig(buf, len); } break;
                        case Protocol.VIDEO_FRAME: {
                            byte[] f = new byte[len];
                            System.arraycopy(buf, 0, f, 0, len);
                            vq.add(new Object[]{f, pts, (flags & 1) != 0});
                            statIn++;
                            break;
                        }
                        case Protocol.AUDIO_CONFIG: onAudioConfig(buf, len); break;
                        case Protocol.AUDIO_FRAME: onAudioFrame(buf, len, pts); break;
                        default: break;
                    }
                }
            } catch (Exception e) {
                Log.i(TAG, "session ended: " + e);
            } finally {
                release();
                sessions.remove(this);
                if (audioSession == this) {
                    audioSession = null;
                    if (!sessions.isEmpty()) setAudio(sessions.get(0));
                }
                if (soloSession == this) soloSession = null;
                runOnUiThread(() -> { if (tile != null) grid.removeView(tile); });
                relayout();
                if (!closing && sessions.isEmpty()) showWaiting(sender.isEmpty() ? null : sender + " stopped casting.");
            }
        }

        private int readInt(byte[] b, int o) {
            return ((b[o] & 0xff) << 24) | ((b[o + 1] & 0xff) << 16) | ((b[o + 2] & 0xff) << 8) | (b[o + 3] & 0xff);
        }

        private void onVideoConfig(byte[] b, int len) throws Exception {
            int w = readInt(b, 0), h = readInt(b, 4);
            stopVideo();
            SurfaceHolder sh = holder;
            if (sh == null) throw new Exception("no surface");
            MediaFormat f = MediaFormat.createVideoFormat(vmime, w, h);
            f.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, Math.max(2 << 20, w * h));
            if (Build.VERSION.SDK_INT >= 30) f.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
            f.setInteger(MediaFormat.KEY_PRIORITY, 0);
            f.setInteger(MediaFormat.KEY_FRAME_RATE, fps);
            if (Build.VERSION.SDK_INT >= 23) f.setInteger(MediaFormat.KEY_OPERATING_RATE, Short.MAX_VALUE);
            MediaCodec c;
            try {
                c = MediaCodec.createDecoderByType(vmime);
                c.configure(f, sh.getSurface(), null, 0);
                c.start();
            } catch (Exception e) {   // most often: the TV has no free hardware decoder for one more screen
                Log.w(TAG, "decoder start failed: " + e);
                runOnUiThread(() -> {
                    label.setText(sender + ": this device can't show another screen at this size. "
                            + "Lower the resolution on the sender.");
                    label.setVisibility(View.VISIBLE);
                });
                return;
            }
            video = c;
            int idx = c.dequeueInputBuffer(500_000);
            if (idx >= 0) {
                ByteBuffer ib = c.getInputBuffer(idx);
                ib.clear();
                ib.put(b, 8, len - 8);
                c.queueInputBuffer(idx, 0, len - 8, 0, MediaCodec.BUFFER_FLAG_CODEC_CONFIG);
            }
            needKey = true;
            vw = w;
            vh = h;
            relayout();
            final MediaCodec codec = c;
            videoOut = new Thread(() -> {
                MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
                try {
                    while (!done && video == codec) {
                        int o = codec.dequeueOutputBuffer(info, 20_000);
                        if (o >= 0) codec.releaseOutputBuffer(o, System.nanoTime());   // show now = lowest delay
                    }
                } catch (Exception ignored) {}
            }, "multicast-vout");
            videoOut.start();
        }

        /** Feeds the decoder; if frames pile up (slow Wi-Fi or decoder) it jumps to the newest key frame. */
        private void decodeLoop() {
            long lastLog = System.currentTimeMillis();
            try {
                while (!done) {
                    Object[] f = vq.poll(200, TimeUnit.MILLISECONDS);
                    if (System.currentTimeMillis() - lastLog > 2000) {
                        Log.i(TAG, sender + ": frames in=" + statIn + " decoded=" + statDec + " dropped=" + statDrop
                                + " queue=" + vq.size() + " screens=" + sessions.size());
                        statIn = statDec = statDrop = 0;
                        lastLog = System.currentTimeMillis();
                    }
                    if (f == null) continue;
                    if (vq.size() > Math.max(8, fps / 4)) {          // > ~250 ms behind: jump ahead
                        Object[] newestKey = null;
                        for (Object[] o : vq) if ((boolean) o[2]) newestKey = o;
                        if (newestKey != null) {
                            while (vq.peekFirst() != newestKey) { vq.pollFirst(); statDrop++; }
                            statDrop++;
                            f = vq.pollFirst();
                        } else if (vq.size() > fps) {
                            statDrop += vq.size() + 1;
                            vq.clear();
                            needKey = true;
                            continue;
                        }
                    }
                    byte[] d = (byte[]) f[0];
                    onVideoFrame(d, d.length, (long) f[1], (boolean) f[2]);
                }
            } catch (InterruptedException ignored) {}
        }

        private void onVideoFrame(byte[] b, int len, long pts, boolean key) {
            if (needKey && !key) { statDrop++; return; }
            synchronized (this) {
                MediaCodec c = video;
                if (c == null) return;
                try {
                    int idx = -1;
                    for (int tries = 0; tries < 10 && idx < 0 && !done; tries++) idx = c.dequeueInputBuffer(100_000);
                    if (idx < 0) { needKey = true; return; }
                    ByteBuffer ib = c.getInputBuffer(idx);
                    ib.clear();
                    if (ib.capacity() < len) { c.queueInputBuffer(idx, 0, 0, pts, 0); needKey = true; return; }
                    ib.put(b, 0, len);
                    c.queueInputBuffer(idx, 0, len, pts, 0);
                    needKey = false;
                    statDec++;
                } catch (Exception e) {
                    needKey = true;
                }
            }
        }

        // ---- sound: only the chosen screen decodes and plays its audio
        private void onAudioConfig(byte[] b, int len) {
            arate = readInt(b, 0);
            ach = readInt(b, 4);
            byte[] a = new byte[len - 8];
            System.arraycopy(b, 8, a, 0, a.length);
            asc = a;
            stopAudio();
            if (audioSession == this) startAudioIfReady();
        }

        void startAudioIfReady() {
          synchronized (audioLock) {
            if (asc == null || audioDec != null || done) return;
            try {
                int rate = arate, ch = ach;
                MediaFormat f = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_AAC, rate, ch);
                f.setByteBuffer("csd-0", ByteBuffer.wrap(asc));
                f.setInteger(MediaFormat.KEY_IS_ADTS, 0);
                MediaCodec d = MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_AUDIO_AAC);
                d.configure(f, null, null, 0);
                d.start();
                int chMask = ch == 1 ? AudioFormat.CHANNEL_OUT_MONO : AudioFormat.CHANNEL_OUT_STEREO;
                int minBuf = AudioTrack.getMinBufferSize(rate, chMask, AudioFormat.ENCODING_PCM_16BIT);
                AudioTrack.Builder tb = new AudioTrack.Builder()
                        .setAudioAttributes(new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                                .setContentType(AudioAttributes.CONTENT_TYPE_MOVIE).build())
                        .setAudioFormat(new AudioFormat.Builder().setSampleRate(rate).setChannelMask(chMask)
                                .setEncoding(AudioFormat.ENCODING_PCM_16BIT).build())
                        .setBufferSizeInBytes(Math.max(minBuf * 2, rate * ch * 2 / 10))
                        .setTransferMode(AudioTrack.MODE_STREAM);
                if (Build.VERSION.SDK_INT >= 26) tb.setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY);
                AudioTrack t = tb.build();
                t.play();
                audioDec = d;
                track = t;
                audioOut = new Thread(() -> {
                    MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
                    long written = 0;
                    byte[] pcm = new byte[16384];
                    try {
                        while (!done && audioDec == d) {
                            int o = d.dequeueOutputBuffer(info, 20_000);
                            if (o < 0) continue;
                            ByteBuffer ob = d.getOutputBuffer(o);
                            if (ob != null && info.size > 0) {
                                long playing = t.getPlaybackHeadPosition() & 0xffffffffL;
                                long backlogMs = (written - playing) * 1000L / rate;
                                if (backlogMs < 250) {               // drop audio that has fallen behind the picture
                                    if (pcm.length < info.size) pcm = new byte[info.size];
                                    ob.position(info.offset);
                                    ob.get(pcm, 0, info.size);
                                    t.write(pcm, 0, info.size);
                                    written += info.size / (ch * 2);
                                }
                            }
                            d.releaseOutputBuffer(o, false);
                        }
                    } catch (Exception ignored) {}
                }, "multicast-aout");
                audioOut.start();
            } catch (Exception e) {
                Log.w(TAG, "audio start failed: " + e);
            }
          }
        }

        private void onAudioFrame(byte[] b, int len, long pts) {
            MediaCodec d = audioDec;
            if (d == null) return;
            try {
                int idx = d.dequeueInputBuffer(10_000);
                if (idx < 0) return;
                ByteBuffer ib = d.getInputBuffer(idx);
                ib.clear();
                ib.put(b, 0, Math.min(len, ib.remaining()));
                d.queueInputBuffer(idx, 0, len, pts, 0);
            } catch (Exception ignored) {}
        }

        private void stopVideo() {
            MediaCodec c = video;
            video = null;
            if (videoOut != null) { try { videoOut.join(300); } catch (InterruptedException ignored) {} }
            if (c != null) { try { c.stop(); } catch (Exception ignored) {} c.release(); }
        }

        void stopAudio() {
          synchronized (audioLock) {
            MediaCodec d = audioDec;
            audioDec = null;
            if (audioOut != null) { try { audioOut.join(300); } catch (InterruptedException ignored) {} audioOut = null; }
            if (d != null) { try { d.stop(); } catch (Exception ignored) {} d.release(); }
            if (track != null) { try { track.stop(); } catch (Exception ignored) {} track.release(); track = null; }
          }
        }

        private void release() {
            done = true;
            if (decodeThread != null) decodeThread.interrupt();
            stopVideo();
            stopAudio();
            try { socket.close(); } catch (Exception ignored) {}
        }
    }

    @Override protected void onResume() { super.onResume(); hideSystemUi(); }

    @Override
    protected void onDestroy() {
        closing = true;
        if (responder != null) responder.shutdown();
        for (ServerSocket s : servers) { try { s.close(); } catch (Exception ignored) {} }
        for (Session s : sessions) s.close();
        super.onDestroy();
    }
}

package com.multicast.app;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.hardware.display.DisplayManager;
import android.hardware.display.VirtualDisplay;
import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioPlaybackCaptureConfiguration;
import android.media.AudioRecord;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.media.MediaFormat;
import android.media.projection.MediaProjection;
import android.media.projection.MediaProjectionManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.DisplayMetrics;
import android.view.Display;
import android.view.Surface;

import java.io.BufferedOutputStream;
import java.io.DataOutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.util.ArrayList;
import java.util.Iterator;
import java.util.List;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.LinkedBlockingDeque;
import java.util.concurrent.TimeUnit;

/**
 * Captures the screen (+ playing audio), encodes it ONCE with the hardware encoder and sends it to every chosen
 * screen. Each screen has its own queue: a slow one skips to the next key frame without holding back the others.
 */
public class CastService extends Service {

    public static final String ACTION_STOP = "com.multicast.app.STOP", ACTION_ADD = "com.multicast.app.ADD";
    public static final String EXTRA_RESULT = "result", EXTRA_DATA = "data", EXTRA_HOSTS = "hosts", EXTRA_PORTS = "ports",
            EXTRA_NAMES = "names", EXTRA_BOX = "box", EXTRA_FPS = "fps", EXTRA_MBPS = "mbps",
            EXTRA_HEVC = "hevc", EXTRA_AUDIO = "audio", EXTRA_MUTE = "muteLocal";

    public interface Listener { void onCastState(boolean running, String text); }

    private static volatile Listener listener;
    private static volatile boolean running;
    private static volatile String stateText = "";
    private static volatile CastService instance;

    public static void setListener(Listener l) {
        listener = l;
        if (l != null) l.onCastState(running, stateText);
    }

    public static boolean isRunning() { return running; }

    /** Names of the screens receiving right now. */
    public static List<String> screens() {
        List<String> out = new ArrayList<>();
        CastService s = instance;
        if (s != null) for (Target t : s.targets) out.add(t.name);
        return out;
    }

    private static void publish(boolean run, String text) {
        running = run;
        stateText = text;
        Listener l = listener;
        if (l != null) l.onCastState(run, text);
    }

    /** One receiving screen. */
    private final class Target {
        final String host, name;
        final int port;
        final LinkedBlockingDeque<byte[]> q = new LinkedBlockingDeque<>();   // first byte of each = packet type
        volatile int videoQueued;
        volatile boolean waitKey = true, closed;
        Socket socket;

        Target(String host, int port, String name) { this.host = host; this.port = port; this.name = name; }

        void open(String hello) throws Exception {
            Socket s = new Socket();
            s.setTcpNoDelay(true);
            s.setSendBufferSize(256 * 1024);    // keep queueing in the app, where frames can be dropped
            s.connect(new InetSocketAddress(host, port), 6000);
            socket = s;
            DataOutputStream out = new DataOutputStream(new BufferedOutputStream(s.getOutputStream(), 1 << 20));
            Protocol.writeHeader(out, hello);
            Thread w = new Thread(() -> writerLoop(out), "multicast-writer-" + host);
            w.start();
        }

        void put(byte[] pkt) {
            if (closed) return;
            if (pkt[0] == Protocol.VIDEO_FRAME) videoQueued++;
            q.add(pkt);
        }

        void dropVideo() {
            for (Iterator<byte[]> it = q.iterator(); it.hasNext(); ) {
                if (it.next()[0] == Protocol.VIDEO_FRAME) { it.remove(); videoQueued--; }
            }
            if (videoQueued < 0) videoQueued = 0;
        }

        void writerLoop(DataOutputStream out) {
            try {
                while (!closed && !stopping) {
                    byte[] p = q.poll(200, TimeUnit.MILLISECONDS);
                    if (p == null) continue;
                    if (p[0] == Protocol.VIDEO_FRAME) videoQueued = Math.max(0, videoQueued - 1);
                    out.write(p);
                    if (q.isEmpty()) out.flush();
                }
            } catch (Exception e) {
                // this screen went away
            }
            close();
            if (!stopping) onTargetGone(this);
        }

        void close() {
            closed = true;
            try { if (socket != null) socket.close(); } catch (Exception ignored) {}
            q.clear();
        }
    }

    private final CopyOnWriteArrayList<Target> targets = new CopyOnWriteArrayList<>();
    private volatile boolean stopping;
    private MediaProjection projection;
    private VirtualDisplay virtualDisplay;
    private MediaCodec videoCodec;
    private Surface inputSurface;
    private Thread videoThread, audioThread;
    private HandlerThread bgThread;
    private Handler bg;
    private PowerManager.WakeLock wakeLock;
    private DisplayManager.DisplayListener displayListener;

    private String mime;
    private int boxLong, boxShort, fps, bitrate, curW, curH, dpi;
    private boolean muteLocal, withAudio;
    private volatile int savedVolume = -1;
    private volatile byte[] lastVideoCfg, lastAudioCfg;
    private String hello;

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null || ACTION_STOP.equals(intent.getAction())) {
            shutdown("Stopped.");
            return START_NOT_STICKY;
        }
        if (ACTION_ADD.equals(intent.getAction())) {
            if (running) addTargets(intent.getStringArrayExtra(EXTRA_HOSTS), intent.getIntArrayExtra(EXTRA_PORTS),
                    intent.getStringArrayExtra(EXTRA_NAMES));
            return START_NOT_STICKY;
        }
        if (running) return START_NOT_STICKY;
        instance = this;
        stopping = false;
        final String[] hosts = intent.getStringArrayExtra(EXTRA_HOSTS);
        final int[] ports = intent.getIntArrayExtra(EXTRA_PORTS);
        final String[] names = intent.getStringArrayExtra(EXTRA_NAMES);
        String label = names == null ? "" : String.join(", ", names);
        startInForeground(label);
        publish(true, "Connecting to " + label + "…");

        int resultCode = intent.getIntExtra(EXTRA_RESULT, 0);
        Intent data = intent.getParcelableExtra(EXTRA_DATA);
        MediaProjectionManager mpm = (MediaProjectionManager) getSystemService(MEDIA_PROJECTION_SERVICE);
        projection = mpm.getMediaProjection(resultCode, data);
        if (projection == null || hosts == null || hosts.length == 0) {
            shutdown("Screen capture permission was not given.");
            return START_NOT_STICKY;
        }
        bgThread = new HandlerThread("multicast-bg");
        bgThread.start();
        bg = new Handler(bgThread.getLooper());
        projection.registerCallback(new MediaProjection.Callback() {
            @Override public void onStop() { shutdown("Screen sharing ended."); }
        }, bg);

        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "multicast:cast");
        wakeLock.acquire(6 * 60 * 60 * 1000L);

        int box = intent.getIntExtra(EXTRA_BOX, 0);           // 0 = native, else short side (2160/1440/1080/720)
        boxShort = box;
        boxLong = box == 0 ? 0 : box * 16 / 9;
        fps = intent.getIntExtra(EXTRA_FPS, 60);
        bitrate = intent.getIntExtra(EXTRA_MBPS, 20) * 1_000_000;
        boolean wantHevc = intent.getBooleanExtra(EXTRA_HEVC, true);
        final boolean audio = intent.getBooleanExtra(EXTRA_AUDIO, true);
        muteLocal = intent.getBooleanExtra(EXTRA_MUTE, true);
        mime = wantHevc && hasEncoder(MediaFormat.MIMETYPE_VIDEO_HEVC)
                ? MediaFormat.MIMETYPE_VIDEO_HEVC : MediaFormat.MIMETYPE_VIDEO_AVC;
        withAudio = audio && Build.VERSION.SDK_INT >= 29
                && checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED;
        hello = "{\"name\":\"" + Protocol.esc(Build.MANUFACTURER + " " + Build.MODEL)
                + "\",\"codec\":\"" + (isHevc() ? "hevc" : "avc") + "\",\"fps\":" + fps + ",\"audio\":" + withAudio
                + ",\"kind\":\"phone\",\"id\":\"" + Long.toHexString(System.nanoTime()) + "\"}";

        new Thread(() -> {
            addTargets(hosts, ports, names);
            if (targets.isEmpty()) {
                shutdown("Could not connect to " + label + ". Is MultiCast open and ready to receive there?");
                return;
            }
            bg.post(this::startVideo);
            if (withAudio) {
                audioThread = new Thread(this::audioLoop, "multicast-audio");
                audioThread.start();
            }
            publishCasting();
        }, "multicast-connect").start();
        return START_NOT_STICKY;
    }

    private boolean isHevc() { return MediaFormat.MIMETYPE_VIDEO_HEVC.equals(mime); }

    private void publishCasting() {
        List<String> n = screens();
        publish(true, "Casting to " + (n.isEmpty() ? "…" : String.join(", ", n)) + " · " + (isHevc() ? "HEVC" : "H.264")
                + " · " + (bitrate / 1_000_000) + " Mbps" + (withAudio ? " · with sound" : " · no sound"));
    }

    /** Connects to more screens (in parallel). Late joiners get the codec setup, then start at a fresh key frame. */
    private void addTargets(String[] hosts, int[] ports, String[] names) {
        if (hosts == null) return;
        List<Thread> ts = new ArrayList<>();
        final List<String> failed = new CopyOnWriteArrayList<>();
        for (int i = 0; i < hosts.length; i++) {
            final String h = hosts[i];
            final int p = ports != null && i < ports.length ? ports[i] : Protocol.STREAM_PORT;
            final String n = names != null && i < names.length ? names[i] : h;
            boolean dup = false;
            for (Target t : targets) if (t.host.equals(h)) dup = true;
            if (dup) continue;
            Thread th = new Thread(() -> {
                Target t = new Target(h, p, n);
                try {
                    t.open(hello);
                    byte[] vc = lastVideoCfg, ac = lastAudioCfg;
                    if (vc != null) t.put(vc);
                    if (ac != null) t.put(ac);
                    targets.add(t);
                } catch (Exception e) {
                    failed.add(n);
                }
            });
            th.start();
            ts.add(th);
        }
        for (Thread th : ts) { try { th.join(8000); } catch (InterruptedException ignored) {} }
        MediaCodec c = videoCodec;
        if (c != null) requestKeyFrame(c);
        if (running && videoCodec != null) {
            publishCasting();
            if (!failed.isEmpty()) publish(true, stateText + "\nCould not reach: " + String.join(", ", failed));
        }
    }

    private void onTargetGone(Target t) {
        targets.remove(t);
        if (targets.isEmpty()) shutdown("Every screen stopped receiving.");
        else publishCasting();
    }

    private void broadcast(byte[] pkt, boolean key) {
        for (Target t : targets) {
            if (pkt[0] == Protocol.VIDEO_FRAME) {
                if (t.videoQueued > Math.max(4, fps / 6)) {     // this screen's Wi-Fi is behind: skip to a key frame
                    t.dropVideo();
                    t.waitKey = true;
                    MediaCodec c = videoCodec;
                    if (c != null) requestKeyFrame(c);
                }
                if (t.waitKey && !key) continue;
                t.waitKey = false;
            }
            t.put(pkt);
        }
    }

    // ------------------------------------------------------------------ notification

    private void startInForeground(String target) {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= 26)
            nm.createNotificationChannel(new NotificationChannel("cast", "Screen casting", NotificationManager.IMPORTANCE_LOW));
        PendingIntent stop = PendingIntent.getService(this, 1, new Intent(this, CastService.class).setAction(ACTION_STOP),
                PendingIntent.FLAG_IMMUTABLE);
        PendingIntent open = PendingIntent.getActivity(this, 2, new Intent(this, MainActivity.class),
                PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder b = Build.VERSION.SDK_INT >= 26 ? new Notification.Builder(this, "cast") : new Notification.Builder(this);
        Notification n = b.setSmallIcon(android.R.drawable.ic_menu_upload)
                .setContentTitle("MultiCast is sharing your screen")
                .setContentText("To " + target)
                .setContentIntent(open)
                .setOngoing(true)
                .addAction(new Notification.Action.Builder(null, "Stop", stop).build())
                .build();
        if (Build.VERSION.SDK_INT >= 29) startForeground(7, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION);
        else startForeground(7, n);
    }

    // ------------------------------------------------------------------ video

    private static boolean hasEncoder(String mime) {
        for (MediaCodecInfo ci : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
            if (!ci.isEncoder()) continue;
            for (String t : ci.getSupportedTypes()) if (t.equalsIgnoreCase(mime)) return true;
        }
        return false;
    }

    private int[] targetSize() {
        DisplayManager dm = (DisplayManager) getSystemService(Context.DISPLAY_SERVICE);
        Display d = dm.getDisplay(Display.DEFAULT_DISPLAY);
        DisplayMetrics m = new DisplayMetrics();
        d.getRealMetrics(m);
        dpi = m.densityDpi;
        int w = m.widthPixels, h = m.heightPixels;
        double s = 1.0;
        if (boxShort > 0) {
            int lng = Math.max(w, h), sht = Math.min(w, h);
            s = Math.min(1.0, Math.min((double) boxLong / lng, (double) boxShort / sht));
        }
        int tw = Math.max(16, (int) Math.round(w * s / 16.0) * 16);
        int th = Math.max(16, (int) Math.round(h * s / 16.0) * 16);
        for (int i = 0; i < 8; i++) {          // shrink until the hardware encoder accepts the size
            if (sizeSupported(tw, th)) break;
            tw = Math.max(16, (int) (tw * 0.85) / 16 * 16);
            th = Math.max(16, (int) (th * 0.85) / 16 * 16);
        }
        return new int[]{tw, th};
    }

    private boolean sizeSupported(int w, int h) {
        for (MediaCodecInfo ci : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
            if (!ci.isEncoder()) continue;
            for (String t : ci.getSupportedTypes()) {
                if (!t.equalsIgnoreCase(mime)) continue;
                try {
                    MediaCodecInfo.VideoCapabilities vc = ci.getCapabilitiesForType(t).getVideoCapabilities();
                    if (vc != null && vc.isSizeSupported(w, h)) return true;
                } catch (Exception ignored) {}
            }
        }
        return false;
    }

    /** Runs on the bg handler: (re)creates the encoder for the current screen orientation. */
    private void startVideo() {
        if (stopping) return;
        try {
            int[] sz = targetSize();
            if (videoCodec != null && sz[0] == curW && sz[1] == curH) return;
            stopVideoCodec();
            curW = sz[0];
            curH = sz[1];
            MediaFormat f = MediaFormat.createVideoFormat(mime, curW, curH);
            f.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
            f.setInteger(MediaFormat.KEY_BIT_RATE, bitrate);
            f.setInteger(MediaFormat.KEY_FRAME_RATE, fps);
            f.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 2);
            f.setLong(MediaFormat.KEY_REPEAT_PREVIOUS_FRAME_AFTER, 1_000_000L / 10);
            f.setInteger(MediaFormat.KEY_PRIORITY, 0);
            if (Build.VERSION.SDK_INT >= 30) f.setInteger(MediaFormat.KEY_LATENCY, 1);
            if (Build.VERSION.SDK_INT >= 23) f.setInteger(MediaFormat.KEY_OPERATING_RATE, fps);
            MediaCodec c = MediaCodec.createEncoderByType(mime);
            c.configure(f, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
            inputSurface = c.createInputSurface();
            c.start();
            videoCodec = c;
            if (virtualDisplay == null) {
                virtualDisplay = projection.createVirtualDisplay("MultiCast", curW, curH, dpi,
                        DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR, inputSurface, null, bg);
                watchRotation();
            } else {
                virtualDisplay.resize(curW, curH, dpi);
                virtualDisplay.setSurface(inputSurface);
            }
            for (Target t : targets) t.waitKey = true;
            final MediaCodec codec = c;
            videoThread = new Thread(() -> drainVideo(codec), "multicast-video");
            videoThread.start();
        } catch (Exception e) {
            shutdown("The video encoder failed: " + e.getMessage());
        }
    }

    private void watchRotation() {
        DisplayManager dm = (DisplayManager) getSystemService(Context.DISPLAY_SERVICE);
        displayListener = new DisplayManager.DisplayListener() {
            @Override public void onDisplayAdded(int id) {}
            @Override public void onDisplayRemoved(int id) {}
            @Override public void onDisplayChanged(int id) {
                if (id == Display.DEFAULT_DISPLAY) bg.postDelayed(CastService.this::startVideo, 150);
            }
        };
        dm.registerDisplayListener(displayListener, bg);
    }

    private void stopVideoCodec() {
        MediaCodec c = videoCodec;
        videoCodec = null;
        if (c != null) {
            try { c.stop(); } catch (Exception ignored) {}
            try { c.release(); } catch (Exception ignored) {}
        }
        if (videoThread != null) {
            try { videoThread.join(500); } catch (InterruptedException ignored) {}
            videoThread = null;
        }
        if (inputSurface != null) { inputSurface.release(); inputSurface = null; }
    }

    private void drainVideo(MediaCodec c) {
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        final int w = curW, h = curH;
        try {
            while (!stopping && c == videoCodec) {
                int idx = c.dequeueOutputBuffer(info, 20_000);
                if (idx < 0) continue;
                ByteBuffer b = c.getOutputBuffer(idx);
                if (b != null && info.size > 0) {
                    byte[] data = new byte[info.size];
                    b.position(info.offset);
                    b.get(data);
                    if ((info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0) {
                        byte[] p = Protocol.packet(Protocol.VIDEO_CONFIG, 0, 0, Protocol.ints(w, h), data);
                        lastVideoCfg = p;
                        broadcast(p, false);
                    } else {
                        boolean key = (info.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0;
                        broadcast(Protocol.packet(Protocol.VIDEO_FRAME, key ? 1 : 0, info.presentationTimeUs, null, data), key);
                    }
                }
                c.releaseOutputBuffer(idx, false);
            }
        } catch (Exception ignored) {
            // codec was stopped (rotation or shutdown)
        }
    }

    private static void requestKeyFrame(MediaCodec c) {
        try {
            Bundle p = new Bundle();
            p.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0);
            c.setParameters(p);
        } catch (Exception ignored) {}
    }

    // ------------------------------------------------------------------ audio

    private void audioLoop() {
        if (Build.VERSION.SDK_INT < 29) return;
        AudioRecord rec = null;
        MediaCodec aac = null;
        try {
            final int rate = 48000, ch = 2;
            AudioPlaybackCaptureConfiguration cfg = new AudioPlaybackCaptureConfiguration.Builder(projection)
                    .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                    .addMatchingUsage(AudioAttributes.USAGE_GAME)
                    .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                    .build();
            AudioFormat fmt = new AudioFormat.Builder().setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(rate).setChannelMask(AudioFormat.CHANNEL_IN_STEREO).build();
            int minBuf = AudioRecord.getMinBufferSize(rate, AudioFormat.CHANNEL_IN_STEREO, AudioFormat.ENCODING_PCM_16BIT);
            rec = new AudioRecord.Builder().setAudioFormat(fmt).setBufferSizeInBytes(Math.max(minBuf * 2, 16384))
                    .setAudioPlaybackCaptureConfig(cfg).build();
            MediaFormat af = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_AAC, rate, ch);
            af.setInteger(MediaFormat.KEY_AAC_PROFILE, MediaCodecInfo.CodecProfileLevel.AACObjectLC);
            af.setInteger(MediaFormat.KEY_BIT_RATE, 256_000);
            af.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 16384);
            aac = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_AUDIO_AAC);
            aac.configure(af, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
            aac.start();
            rec.startRecording();
            AudioManager am = (AudioManager) getSystemService(AUDIO_SERVICE);
            if (muteLocal) muteSpeaker(am);
            long lastMuteCheck = System.currentTimeMillis();
            byte[] pcm = new byte[4096];
            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
            long startNs = System.nanoTime();
            while (!stopping) {
                if (muteLocal && System.currentTimeMillis() - lastMuteCheck > 700) {   // keep the phone silent
                    lastMuteCheck = System.currentTimeMillis();
                    muteSpeaker(am);
                }
                int n = rec.read(pcm, 0, pcm.length);
                if (n > 0) {
                    int in = aac.dequeueInputBuffer(10_000);
                    if (in >= 0) {
                        ByteBuffer ib = aac.getInputBuffer(in);
                        ib.clear();
                        ib.put(pcm, 0, Math.min(n, ib.remaining()));
                        aac.queueInputBuffer(in, 0, n, (System.nanoTime() - startNs) / 1000, 0);
                    }
                }
                int out;
                while ((out = aac.dequeueOutputBuffer(info, 0)) >= 0) {
                    ByteBuffer ob = aac.getOutputBuffer(out);
                    if (ob != null && info.size > 0) {
                        byte[] d = new byte[info.size];
                        ob.position(info.offset);
                        ob.get(d);
                        if ((info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0) {
                            byte[] p = Protocol.packet(Protocol.AUDIO_CONFIG, 0, 0, Protocol.ints(rate, ch), d);
                            lastAudioCfg = p;
                            broadcast(p, false);
                        } else {
                            broadcast(Protocol.packet(Protocol.AUDIO_FRAME, 0, info.presentationTimeUs, null, d), false);
                        }
                    }
                    aac.releaseOutputBuffer(out, false);
                }
            }
        } catch (Exception ignored) {
        } finally {
            if (rec != null) { try { rec.stop(); } catch (Exception ignored) {} rec.release(); }
            if (aac != null) { try { aac.stop(); } catch (Exception ignored) {} aac.release(); }
        }
    }

    /** Sound plays only on the receivers: silence this phone's media volume (restored when casting stops). */
    private void muteSpeaker(AudioManager am) {
        try {
            int v = am.getStreamVolume(AudioManager.STREAM_MUSIC);
            if (v == 0) return;
            savedVolume = v;                     // the user may have changed it meanwhile: restore that level later
            am.setStreamVolume(AudioManager.STREAM_MUSIC, 0, 0);
        } catch (Exception ignored) {}
    }

    private void restoreSpeaker() {
        int v = savedVolume;
        savedVolume = -1;
        if (v < 0) return;
        try {
            ((AudioManager) getSystemService(AUDIO_SERVICE)).setStreamVolume(AudioManager.STREAM_MUSIC, v, 0);
        } catch (Exception ignored) {}
    }

    // ------------------------------------------------------------------ shutdown

    private synchronized void shutdown(String why) {
        if (stopping && !running) return;
        stopping = true;
        for (Target t : targets) t.close();
        targets.clear();
        if (displayListener != null) {
            ((DisplayManager) getSystemService(Context.DISPLAY_SERVICE)).unregisterDisplayListener(displayListener);
            displayListener = null;
        }
        stopVideoCodec();
        if (virtualDisplay != null) { virtualDisplay.release(); virtualDisplay = null; }
        if (projection != null) { try { projection.stop(); } catch (Exception ignored) {} projection = null; }
        if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
        if (bgThread != null) bgThread.quitSafely();
        lastVideoCfg = lastAudioCfg = null;
        restoreSpeaker();
        publish(false, why);
        stopForeground(true);
        stopSelf();
        instance = null;
    }

    @Override public void onDestroy() {
        shutdown(stateText.startsWith("Casting") ? "Stopped." : stateText);
        super.onDestroy();
    }
}

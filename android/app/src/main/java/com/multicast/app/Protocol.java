package com.multicast.app;

import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;

/**
 * MultiCast wire protocol (shared with the Windows app; the same stream format as StormCast, so the two work together).
 *
 * TCP to port 47811 (MultiCast) or 47801 (StormCast):  "TVC1" | int32 jsonLength | json (UTF-8)
 * then packets:       uint8 type | uint8 flags | int64 ptsMicros | int32 length | payload
 *   type 1 VIDEO_CONFIG  payload = int32 width | int32 height | codec config (Annex-B SPS/PPS[/VPS])
 *   type 2 VIDEO_FRAME   payload = Annex-B access unit, flags bit0 = key frame
 *   type 3 AUDIO_CONFIG  payload = int32 sampleRate | int32 channels | AAC AudioSpecificConfig
 *   type 4 AUDIO_FRAME   payload = raw AAC frame
 * Discovery: UDP "MULTICAST?" to port 47810 (or "TVCAST?" to 47800 for StormCast); receivers answer with JSON.
 * All integers are big-endian.
 */
public final class Protocol {
    public static final int DISCOVERY_PORT = 47810, STREAM_PORT = 47811;            // MultiCast
    public static final int SC_DISCOVERY_PORT = 47800, SC_STREAM_PORT = 47801;      // StormCast
    public static final byte[] MAGIC = "TVC1".getBytes(StandardCharsets.US_ASCII);
    public static final String DISCOVER = "MULTICAST?", SC_DISCOVER = "TVCAST?";
    public static final int MAX_STREAMS = 4;    // screens one Android device shows at once

    public static final int VIDEO_CONFIG = 1, VIDEO_FRAME = 2, AUDIO_CONFIG = 3, AUDIO_FRAME = 4;

    private Protocol() {}

    public static void writeHeader(DataOutputStream out, String json) throws IOException {
        byte[] b = json.getBytes(StandardCharsets.UTF_8);
        out.write(MAGIC);
        out.writeInt(b.length);
        out.write(b);
        out.flush();
    }

    public static String readHeader(DataInputStream in) throws IOException {
        byte[] m = new byte[4];
        in.readFully(m);
        for (int i = 0; i < 4; i++) if (m[i] != MAGIC[i]) throw new IOException("Not a MultiCast stream");
        int n = in.readInt();
        if (n < 0 || n > 65536) throw new IOException("Bad header");
        byte[] b = new byte[n];
        in.readFully(b);
        return new String(b, StandardCharsets.UTF_8);
    }

    /** Encodes one packet into a byte array (so it can be queued for several receivers). */
    public static byte[] packet(int type, int flags, long pts, byte[] prefix, byte[] data) {
        int pre = prefix == null ? 0 : prefix.length;
        int len = pre + data.length;
        byte[] out = new byte[14 + len];
        out[0] = (byte) type;
        out[1] = (byte) flags;
        for (int i = 0; i < 8; i++) out[2 + i] = (byte) (pts >>> (56 - 8 * i));
        out[10] = (byte) (len >>> 24); out[11] = (byte) (len >>> 16); out[12] = (byte) (len >>> 8); out[13] = (byte) len;
        if (pre > 0) System.arraycopy(prefix, 0, out, 14, pre);
        System.arraycopy(data, 0, out, 14 + pre, data.length);
        return out;
    }

    public static byte[] ints(int a, int b) {
        return new byte[]{(byte) (a >>> 24), (byte) (a >>> 16), (byte) (a >>> 8), (byte) a,
                (byte) (b >>> 24), (byte) (b >>> 16), (byte) (b >>> 8), (byte) b};
    }

    public static String esc(String s) {
        return s.replace("\\", "\\\\").replace("\"", "\\\"");
    }
}

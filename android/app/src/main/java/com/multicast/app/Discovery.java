package com.multicast.app;

import android.content.Context;
import android.net.wifi.WifiManager;

import org.json.JSONObject;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InterfaceAddress;
import java.net.NetworkInterface;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** Finds receivers on the Wi-Fi (MultiCast and StormCast), and answers searches when this device receives. */
public final class Discovery {

    public static final class Device {
        public final String name, host, kind, app;
        public final int port, active;
        public final boolean hevc;
        public Device(String name, String host, int port, String kind, String app, boolean hevc, int active) {
            this.name = name; this.host = host; this.port = port; this.kind = kind; this.app = app;
            this.hevc = hevc; this.active = active;
        }
        public String icon() { return "pc".equals(kind) ? "💻" : "phone".equals(kind) ? "📱" : "📺"; }
        public String detail() {
            return ("multicast".equals(app) ? "MultiCast" : "StormCast") + " · " + host
                    + (active > 0 ? " · showing " + active + " already" : "");
        }
    }

    private Discovery() {}

    /** Asks the whole Wi-Fi and collects answers for timeoutMs. Blocking: call off the UI thread. */
    public static List<Device> search(Context ctx, int timeoutMs) {
        Map<String, Device> found = new LinkedHashMap<>();
        WifiManager wm = (WifiManager) ctx.getApplicationContext().getSystemService(Context.WIFI_SERVICE);
        WifiManager.MulticastLock lock = wm.createMulticastLock("multicast-search");
        lock.acquire();
        try (DatagramSocket s = new DatagramSocket()) {
            s.setBroadcast(true);
            s.setSoTimeout(250);
            byte[] q1 = Protocol.DISCOVER.getBytes(StandardCharsets.US_ASCII);
            byte[] q2 = Protocol.SC_DISCOVER.getBytes(StandardCharsets.US_ASCII);
            List<InetAddress> targets = broadcastAddresses();
            List<InetAddress> sweep = subnetHosts();
            int sweeps = 0;
            long end = System.currentTimeMillis() + timeoutMs, nextSend = 0;
            byte[] buf = new byte[2048];
            while (System.currentTimeMillis() < end) {
                if (System.currentTimeMillis() >= nextSend) {
                    List<InetAddress> now = new ArrayList<>(targets);
                    if (sweeps++ < 2) now.addAll(sweep);   // routers often drop broadcasts: ask each address too
                    for (InetAddress a : now) {
                        try { s.send(new DatagramPacket(q1, q1.length, a, Protocol.DISCOVERY_PORT)); } catch (Exception ignored) {}
                        try { s.send(new DatagramPacket(q2, q2.length, a, Protocol.SC_DISCOVERY_PORT)); } catch (Exception ignored) {}
                    }
                    nextSend = System.currentTimeMillis() + 500;
                }
                DatagramPacket p = new DatagramPacket(buf, buf.length);
                try {
                    s.receive(p);
                } catch (SocketTimeoutException e) {
                    continue;
                }
                try {
                    JSONObject o = new JSONObject(new String(p.getData(), 0, p.getLength(), StandardCharsets.UTF_8));
                    String host = p.getAddress().getHostAddress();
                    if (isLocal(host)) continue;
                    String app = o.optString("app", p.getPort() == Protocol.SC_DISCOVERY_PORT ? "stormcast" : "multicast");
                    int port = o.optInt("port", "multicast".equals(app) ? Protocol.STREAM_PORT : Protocol.SC_STREAM_PORT);
                    Device d = new Device(o.optString("name", host), host, port, o.optString("kind", "tv"), app,
                            o.optBoolean("hevc", true), o.optInt("active", 0));
                    Device old = found.get(host);
                    if (old == null || (!"multicast".equals(old.app) && "multicast".equals(app))) found.put(host, d);
                } catch (Exception ignored) {}
            }
        } catch (Exception ignored) {
        } finally {
            lock.release();
        }
        return new ArrayList<>(found.values());
    }

    static List<InetAddress> broadcastAddresses() {
        List<InetAddress> out = new ArrayList<>();
        try {
            out.add(InetAddress.getByName("255.255.255.255"));
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!ni.isUp() || ni.isLoopback()) continue;
                for (InterfaceAddress ia : ni.getInterfaceAddresses()) if (ia.getBroadcast() != null) out.add(ia.getBroadcast());
            }
        } catch (Exception ignored) {}
        return out;
    }

    static List<InetAddress> subnetHosts() {
        List<InetAddress> out = new ArrayList<>();
        try {
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!ni.isUp() || ni.isLoopback()) continue;
                for (InterfaceAddress ia : ni.getInterfaceAddresses()) {
                    if (!(ia.getAddress() instanceof Inet4Address) || ia.getNetworkPrefixLength() < 22) continue;
                    byte[] b = ia.getAddress().getAddress();
                    for (int i = 1; i < 255; i++) {
                        b[3] = (byte) i;
                        out.add(InetAddress.getByAddress(b.clone()));
                    }
                }
            }
        } catch (Exception ignored) {}
        return out;
    }

    static boolean isLocal(String host) {
        try {
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces()))
                for (InetAddress a : Collections.list(ni.getInetAddresses()))
                    if (a.getHostAddress().equals(host)) return true;
        } catch (Exception ignored) {}
        return false;
    }

    public static String localIp() {
        try {
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!ni.isUp() || ni.isLoopback()) continue;
                for (InetAddress a : Collections.list(ni.getInetAddresses()))
                    if (a instanceof Inet4Address && !a.isLoopbackAddress()) return a.getHostAddress();
            }
        } catch (Exception ignored) {}
        return "?";
    }

    /** Answers searches while receiving. Also answers StormCast searches when the StormCast port is ours. */
    public static final class Responder {
        public interface Count { int active(); }

        private final String name, kind;
        private final int maxW, maxH, fps4k, fps1440;
        private final boolean hevc;
        private final Count count;
        private final WifiManager.MulticastLock lock;
        private final List<DatagramSocket> sockets = new ArrayList<>();
        private volatile boolean stopped;

        public Responder(Context ctx, String name, String kind, int maxW, int maxH, boolean hevc, int fps4k, int fps1440,
                         Count count) {
            this.name = name; this.kind = kind; this.maxW = maxW; this.maxH = maxH; this.hevc = hevc;
            this.fps4k = fps4k; this.fps1440 = fps1440; this.count = count;
            WifiManager wm = (WifiManager) ctx.getApplicationContext().getSystemService(Context.WIFI_SERVICE);
            lock = wm.createMulticastLock("multicast-receiver");
        }

        private String reply(String app, int port) {
            return "{\"name\":\"" + Protocol.esc(name) + "\",\"port\":" + port + ",\"kind\":\"" + kind
                    + "\",\"app\":\"" + app + "\",\"maxW\":" + maxW + ",\"maxH\":" + maxH + ",\"hevc\":" + hevc
                    + ",\"fps4k\":" + fps4k + ",\"fps1440\":" + fps1440 + ",\"slots\":" + Protocol.MAX_STREAMS
                    + ",\"active\":" + count.active() + "}";
        }

        public void start(boolean stormcastToo) {
            lock.acquire();
            serve(Protocol.DISCOVERY_PORT, Protocol.DISCOVER, "multicast", Protocol.STREAM_PORT);
            if (stormcastToo) serve(Protocol.SC_DISCOVERY_PORT, Protocol.SC_DISCOVER, "stormcast", Protocol.SC_STREAM_PORT);
        }

        private void serve(int port, String query, String app, int streamPort) {
            Thread t = new Thread(() -> {
                try (DatagramSocket s = new DatagramSocket(null)) {
                    s.setReuseAddress(true);
                    s.setBroadcast(true);
                    s.bind(new java.net.InetSocketAddress(port));
                    synchronized (sockets) { sockets.add(s); }
                    byte[] buf = new byte[256];
                    while (!stopped) {
                        DatagramPacket p = new DatagramPacket(buf, buf.length);
                        s.receive(p);
                        String q = new String(p.getData(), 0, p.getLength(), StandardCharsets.US_ASCII).trim();
                        if (query.equals(q)) {
                            byte[] r = reply(app, streamPort).getBytes(StandardCharsets.UTF_8);
                            s.send(new DatagramPacket(r, r.length, p.getAddress(), p.getPort()));
                        }
                    }
                } catch (Exception ignored) {}
            }, "multicast-responder-" + port);
            t.setDaemon(true);
            t.start();
        }

        public void shutdown() {
            stopped = true;
            synchronized (sockets) { for (DatagramSocket s : sockets) s.close(); }
            if (lock.isHeld()) lock.release();
        }
    }
}

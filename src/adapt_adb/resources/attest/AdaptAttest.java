package org.adaptadb.attest;

import android.os.Looper;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import java.security.KeyPairGenerator;
import java.security.KeyStore;
import java.security.cert.Certificate;
import java.security.spec.ECGenParameterSpec;

/**
 * ADAPT's hardware lock check, run as the shell user through app_process.
 *
 * It asks Android's key store for one temporary signing key with an attestation certificate, prints
 * the certificate chain and deletes the key. The chain is judged on the computer, not here: a
 * changed phone could make this program say anything, but it cannot sign for the secure hardware.
 *
 * Usage: app_process -Djava.class.path=JAR / org.adaptadb.attest.AdaptAttest chain CHALLENGE_HEX
 * Output: one "ADAPT_ATTEST cert BASE64" line per certificate, leaf first, then "ADAPT_ATTEST ok N",
 * or "ADAPT_ATTEST error CLASS".
 */
public final class AdaptAttest {
    private static final long LIMIT_MS = 30000;

    private AdaptAttest() { }

    public static void main(String[] args) {
        if (args.length != 2 || !args[0].equals("chain") || !args[1].matches("[0-9a-f]{64}")) {
            end("error usage", 2);
        }
        Thread watchdog = new Thread(new Runnable() {
            @Override public void run() {
                try {
                    Thread.sleep(LIMIT_MS);
                } catch (InterruptedException e) {
                    return;
                }
                end("error timeout", 4);
            }
        });
        watchdog.setDaemon(true);
        watchdog.start();
        String alias = "adapt-attest-" + args[1].substring(0, 16);
        KeyStore store = null;
        String result;
        int code = 3;
        try {
            if (Looper.getMainLooper() == null) {
                Looper.prepareMainLooper();
            }
            install();
            store = KeyStore.getInstance("AndroidKeyStore");
            store.load(null);
            KeyPairGenerator generator = KeyPairGenerator.getInstance("EC", "AndroidKeyStore");
            generator.initialize(new KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_SIGN)
                    .setAlgorithmParameterSpec(new ECGenParameterSpec("secp256r1"))
                    .setDigests(KeyProperties.DIGEST_SHA256)
                    .setAttestationChallenge(bytes(args[1])).build());
            generator.generateKeyPair();
            Certificate[] chain = store.getCertificateChain(alias);
            for (Certificate certificate : chain) {
                System.out.println("ADAPT_ATTEST cert " + Base64.encodeToString(certificate.getEncoded(), Base64.NO_WRAP));
            }
            result = "ok " + chain.length;
            code = 0;
        } catch (Throwable t) {
            result = "error " + t.getClass().getSimpleName();
        }
        try {
            if (store != null) {
                store.deleteEntry(alias);
            }
        } catch (Throwable t) {
            result = "error key_left";
            code = 5;
        }
        end(result, code);
    }

    /** app_process starts without the key store provider that every app gets from the system. */
    private static void install() throws Exception {
        String[] names = {"android.security.keystore2.AndroidKeyStoreProvider", "android.security.keystore.AndroidKeyStoreProvider"};
        for (String name : names) {
            try {
                Class.forName(name).getMethod("install").invoke(null);
                return;
            } catch (ClassNotFoundException e) {
                // Android 11 and older use the second name.
            }
        }
    }

    private static byte[] bytes(String hex) {
        byte[] out = new byte[hex.length() / 2];
        for (int i = 0; i < out.length; i++) {
            out[i] = (byte) Integer.parseInt(hex.substring(2 * i, 2 * i + 2), 16);
        }
        return out;
    }

    private static synchronized void end(String line, int code) {
        System.out.println("ADAPT_ATTEST " + line);
        System.out.flush();
        Runtime.getRuntime().halt(code);
    }
}

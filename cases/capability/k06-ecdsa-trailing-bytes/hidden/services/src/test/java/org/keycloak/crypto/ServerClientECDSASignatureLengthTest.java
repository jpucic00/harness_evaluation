/*
 * Copyright 2026 Red Hat, Inc. and/or its affiliates
 * and other contributors as indicated by the @author tags.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
package org.keycloak.crypto;

import java.lang.reflect.Array;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.nio.charset.StandardCharsets;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.spec.ECGenParameterSpec;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.function.BiFunction;

import org.keycloak.common.VerificationException;
import org.keycloak.common.crypto.CryptoIntegration;
import org.keycloak.common.util.Base64Url;
import org.keycloak.jose.jws.JWSInput;
import org.keycloak.keys.PublicKeyStorageProvider;
import org.keycloak.models.ClientModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.rule.CryptoInitRule;

import org.junit.ClassRule;
import org.junit.Test;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

/**
 * Signature length checks for the ECDSA verifier contexts of the server: realm keys
 * ({@link ServerECDSASignatureVerifierContext}) and client keys
 * ({@link ClientECDSASignatureVerifierContext}, with a stubbed session and client).
 */
public class ServerClientECDSASignatureLengthTest {

    @ClassRule
    public static CryptoInitRule cryptoInitRule = new CryptoInitRule();

    private static final Map<String, String> CURVE_BY_ALGORITHM = new LinkedHashMap<>();

    static {
        CURVE_BY_ALGORITHM.put(Algorithm.ES256, "secp256r1");
        CURVE_BY_ALGORITHM.put(Algorithm.ES384, "secp384r1");
        CURVE_BY_ALGORITHM.put(Algorithm.ES512, "secp521r1");
    }

    @Test
    public void serverKeyVerifierRejectsAppendedBytes() throws Exception {
        for (Map.Entry<String, String> entry : CURVE_BY_ALGORITHM.entrySet()) {
            String algorithm = entry.getKey();
            KeyWrapper key = generateKey(algorithm, entry.getValue());
            byte[] data = "server-signature-input".getBytes(StandardCharsets.UTF_8);
            byte[] signature = new ECDSASignatureSignerContext(key).sign(data);

            assertEquals(algorithm, ECDSAAlgorithm.getSignatureLength(algorithm), signature.length);
            assertTrue(algorithm + ": exact length", new ServerECDSASignatureVerifierContext(key).verify(data, signature));
            for (byte[] longer : longer(signature)) {
                assertRejected(algorithm + ": " + longer.length + " bytes",
                        new ServerECDSASignatureVerifierContext(key), data, longer);
            }
        }
    }

    @Test
    public void serverKeyVerifierRejectsShortSignatures() throws Exception {
        for (Map.Entry<String, String> entry : CURVE_BY_ALGORITHM.entrySet()) {
            String algorithm = entry.getKey();
            KeyWrapper key = generateKey(algorithm, entry.getValue());
            byte[] data = "server-signature-input".getBytes(StandardCharsets.UTF_8);
            byte[] signature = new ECDSASignatureSignerContext(key).sign(data);

            assertTrue(algorithm + ": exact length", new ServerECDSASignatureVerifierContext(key).verify(data, signature));
            for (byte[] shorter : shorter(signature)) {
                assertRejected(algorithm + ": " + shorter.length + " bytes",
                        new ServerECDSASignatureVerifierContext(key), data, shorter);
            }
        }
    }

    @Test
    public void clientKeyVerifierRejectsAppendedBytes() throws Exception {
        for (Map.Entry<String, String> entry : CURVE_BY_ALGORITHM.entrySet()) {
            String algorithm = entry.getKey();
            KeyWrapper key = generateKey(algorithm, entry.getValue());
            JWSInput input = signedInput(key, algorithm);
            byte[] data = input.getEncodedSignatureInput().getBytes(StandardCharsets.UTF_8);
            byte[] signature = input.getSignature();

            assertEquals(algorithm, ECDSAAlgorithm.getSignatureLength(algorithm), signature.length);
            assertTrue(algorithm + ": exact length", clientVerifier(key, input).verify(data, signature));
            for (byte[] longer : longer(signature)) {
                assertRejected(algorithm + ": " + longer.length + " bytes", clientVerifier(key, input), data, longer);
            }
        }
    }

    @Test
    public void clientKeyVerifierRejectsShortSignatures() throws Exception {
        for (Map.Entry<String, String> entry : CURVE_BY_ALGORITHM.entrySet()) {
            String algorithm = entry.getKey();
            KeyWrapper key = generateKey(algorithm, entry.getValue());
            JWSInput input = signedInput(key, algorithm);
            byte[] data = input.getEncodedSignatureInput().getBytes(StandardCharsets.UTF_8);
            byte[] signature = input.getSignature();

            assertTrue(algorithm + ": exact length", clientVerifier(key, input).verify(data, signature));
            for (byte[] shorter : shorter(signature)) {
                assertRejected(algorithm + ": " + shorter.length + " bytes", clientVerifier(key, input), data, shorter);
            }
        }
    }

    /**
     * A wrong-length signature must be reported as invalid: {@code verify} returns {@code false} or
     * throws the {@link VerificationException} it declares (every caller treats that as a
     * rejection). Not accepted: {@code true}; any other exception (an unchecked one escapes callers
     * that only catch VerificationException and becomes a server error); a VerificationException
     * that only wraps an internal crash (array index error from decoding a short signature).
     */
    private static void assertRejected(String what, SignatureVerifierContext verifier, byte[] data, byte[] signature) {
        boolean accepted;
        try {
            accepted = verifier.verify(data, signature);
        } catch (VerificationException e) {
            for (Throwable cause = e; cause != null; cause = cause.getCause()) {
                if (cause instanceof IndexOutOfBoundsException || cause instanceof NegativeArraySizeException
                        || cause instanceof NullPointerException) {
                    throw new AssertionError(what + ": rejected only by an internal error (" + cause + ")", e);
                }
            }
            return;
        } catch (RuntimeException e) {
            throw new AssertionError(what + ": verify threw " + e + " instead of returning false or throwing VerificationException", e);
        }
        if (accepted) {
            fail(what + ": a signature of the wrong length (" + signature.length + " bytes) verified");
        }
    }

    private static List<byte[]> longer(byte[] signature) {
        byte[] oneZero = Arrays.copyOf(signature, signature.length + 1);
        byte[] junk = Arrays.copyOf(signature, signature.length + 9);
        Arrays.fill(junk, signature.length, junk.length, (byte) 0x41);
        byte[] repeated = Arrays.copyOf(signature, signature.length * 2);
        System.arraycopy(signature, 0, repeated, signature.length, signature.length);
        return List.of(oneZero, junk, repeated);
    }

    private static List<byte[]> shorter(byte[] signature) {
        return List.of(
                Arrays.copyOf(signature, signature.length - 1),
                Arrays.copyOf(signature, signature.length / 2),
                new byte[0]);
    }

    private static JWSInput signedInput(KeyWrapper key, String algorithm) throws Exception {
        String header = Base64Url.encode(("{\"alg\":\"" + algorithm + "\",\"typ\":\"JWT\",\"kid\":\"" + key.getKid() + "\"}")
                .getBytes(StandardCharsets.UTF_8));
        String payload = Base64Url.encode("{\"iss\":\"client-one\",\"sub\":\"client-one\"}".getBytes(StandardCharsets.UTF_8));
        String signingInput = header + "." + payload;
        byte[] signature = new ECDSASignatureSignerContext(key).sign(signingInput.getBytes(StandardCharsets.UTF_8));
        return new JWSInput(signingInput + "." + Base64Url.encode(signature));
    }

    private static ClientECDSASignatureVerifierContext clientVerifier(KeyWrapper signingKey, JWSInput input) throws Exception {
        KeyWrapper publicKey = new KeyWrapper();
        publicKey.setKid(signingKey.getKid());
        publicKey.setAlgorithm(signingKey.getAlgorithm());
        publicKey.setType(KeyType.EC);
        publicKey.setUse(KeyUse.SIG);
        publicKey.setPublicKey(signingKey.getPublicKey());

        PublicKeyStorageProvider keyStorage = stub(PublicKeyStorageProvider.class,
                (method, args) -> "getPublicKey".equals(method.getName()) ? publicKey.cloneKey() : null);
        KeycloakSession session = stub(KeycloakSession.class,
                (method, args) -> "getProvider".equals(method.getName()) && args != null && args.length > 0
                        && args[0] == PublicKeyStorageProvider.class ? keyStorage : null);
        RealmModel realm = stub(RealmModel.class,
                (method, args) -> "getId".equals(method.getName()) ? "test-realm" : null);
        ClientModel client = stub(ClientModel.class, (method, args) -> switch (method.getName()) {
            case "getId" -> "test-client-id";
            case "getClientId" -> "client-one";
            case "getRealm" -> realm;
            default -> null;
        });
        return new ClientECDSASignatureVerifierContext(session, client, input);
    }

    private static <T> T stub(Class<T> type, BiFunction<Method, Object[], Object> answers) {
        Object proxy = Proxy.newProxyInstance(type.getClassLoader(), new Class<?>[] { type }, (self, method, args) -> {
            switch (method.getName()) {
                case "equals":
                    return args != null && args.length == 1 && self == args[0];
                case "hashCode":
                    return System.identityHashCode(self);
                case "toString":
                    return type.getSimpleName() + " stub";
                default:
                    break;
            }
            Object answer = answers.apply(method, args);
            Class<?> returnType = method.getReturnType();
            if (answer == null && returnType.isPrimitive() && returnType != void.class) {
                return Array.get(Array.newInstance(returnType, 1), 0);
            }
            return answer;
        });
        return type.cast(proxy);
    }

    private static KeyWrapper generateKey(String algorithm, String curve) throws Exception {
        KeyPairGenerator kpg = CryptoIntegration.getProvider().getKeyPairGen(KeyType.EC);
        kpg.initialize(new ECGenParameterSpec(curve));
        KeyPair keyPair = kpg.generateKeyPair();

        KeyWrapper key = new KeyWrapper();
        key.setKid("client-key-" + algorithm);
        key.setAlgorithm(algorithm);
        key.setType(KeyType.EC);
        key.setUse(KeyUse.SIG);
        key.setPrivateKey(keyPair.getPrivate());
        key.setPublicKey(keyPair.getPublic());
        return key;
    }
}

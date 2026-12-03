package org.keycloak.protocol;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;

import jakarta.ws.rs.core.Response;

import org.keycloak.common.Profile;
import org.keycloak.models.ClientModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.protocol.oidc.OIDCConfigAttributes;
import org.keycloak.protocol.saml.SamlConfigAttributes;
import org.keycloak.representations.idm.ComponentRepresentation;
import org.keycloak.util.JsonSerialization;

import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * Every built-in client installation provider, with secrets included and with secrets masked.
 */
public class InstallationSecretMaskingTest {

    private static final String MASK = ComponentRepresentation.SECRET_VALUE;
    private static final String CLIENT_ID = "orders-app";
    private static final String SECRET = "planted-client-secret-4f9d2c71";
    private static final String SIGNING_KEY = "MIIEvQplantedSigningPrivateKeyA1b2C3d4";
    private static final String ENCRYPTION_KEY = "MIIEvQplantedEncryptionPrivateKeyE5f6G7h8";
    private static final String SIGNING_CERT = "MIICplantedSigningCertificateJ9k0L1m2";
    private static final String ENCRYPTION_CERT = "MIICplantedEncryptionCertificateN3o4P5q6";
    private static final List<String> OIDC_PROVIDERS = List.of(
            "keycloak-oidc-keycloak-json", "keycloak-oidc-jboss-subsystem", "keycloak-oidc-jboss-subsystem-cli");
    private static final List<String> SAML_TEXT_PROVIDERS = List.of(
            "keycloak-saml", "keycloak-saml-subsystem", "keycloak-saml-subsystem-cli");

    private static boolean profileCreated;

    @BeforeAll
    public static void createProfile() {
        profileCreated = InstallationStubs.ensureProfile();
    }

    @AfterAll
    public static void resetProfile() {
        if (profileCreated) {
            Profile.reset();
        }
    }

    @Test
    public void oidcInstallationsMaskClientSecret() throws IOException {
        Fixture fixture = Fixture.oidc("client-secret", Map.of());

        for (String providerId : OIDC_PROVIDERS) {
            String masked = fixture.generate(providerId, false);
            assertFalse(masked.contains(SECRET), providerId + " leaks the client secret:\n" + masked);
            assertTrue(masked.contains(MASK), providerId + " has no mask:\n" + masked);
            assertTrue(masked.contains(CLIENT_ID), providerId);

            String full = fixture.generate(providerId, true);
            assertTrue(full.contains(SECRET), providerId + " lost the secret for an admin who may see it:\n" + full);
            assertFalse(full.contains(MASK), providerId);
        }
        assertEquals(Map.of("secret", MASK), credentials(fixture.generate("keycloak-oidc-keycloak-json", false)));
        assertEquals(Map.of("secret", SECRET), credentials(fixture.generate("keycloak-oidc-keycloak-json", true)));
    }

    @Test
    public void oidcInstallationsMaskSignedJwtSecret() throws IOException {
        Fixture fixture = Fixture.oidc("client-secret-jwt", Map.of(OIDCConfigAttributes.TOKEN_ENDPOINT_AUTH_SIGNING_ALG, "HS256"));

        for (String providerId : OIDC_PROVIDERS) {
            String masked = fixture.generate(providerId, false);
            assertFalse(masked.contains(SECRET), providerId + " leaks the client secret:\n" + masked);
            assertTrue(masked.contains(MASK), providerId + " has no mask:\n" + masked);
            assertTrue(masked.contains("HS256"), providerId + " lost the algorithm:\n" + masked);
            assertTrue(fixture.generate(providerId, true).contains(SECRET), providerId);
        }
        assertEquals(Map.of("secret-jwt", Map.of("secret", MASK, "algorithm", "HS256")),
                credentials(fixture.generate("keycloak-oidc-keycloak-json", false)));
        assertEquals(Map.of("secret-jwt", Map.of("secret", SECRET, "algorithm", "HS256")),
                credentials(fixture.generate("keycloak-oidc-keycloak-json", true)));
    }

    @Test
    public void onlyStoredSecretsOfBuiltInAuthenticatorsAreMasked() throws IOException {
        for (String authenticator : List.of("client-jwt", "client-x509", "federated-jwt", "attestation-based")) {
            Fixture fixture = Fixture.oidc(authenticator, Map.of(OIDCConfigAttributes.TOKEN_ENDPOINT_AUTH_SIGNING_ALG, "RS256"));
            for (String providerId : OIDC_PROVIDERS) {
                String masked = fixture.generate(providerId, false);
                assertEquals(fixture.generate(providerId, true), masked, authenticator + " / " + providerId);
                assertFalse(masked.contains(MASK), authenticator + " / " + providerId + ":\n" + masked);
            }
        }

        Fixture signedJwt = Fixture.oidc("client-jwt", Map.of());
        Map<String, Object> jwt = cast(credentials(signedJwt.generate("keycloak-oidc-keycloak-json", false)).get("jwt"));
        assertEquals("REPLACE WITH THE KEYSTORE PASSWORD", jwt.get("client-keystore-password"));
        assertEquals("REPLACE WITH THE KEY PASSWORD IN KEYSTORE", jwt.get("client-key-password"));
        assertEquals(CLIENT_ID, jwt.get("client-key-alias"));

        Fixture clientSecret = Fixture.oidc("client-secret", Map.of());
        assertFalse(clientSecret.generate("keycloak-oidc-keycloak-json", false).contains(SECRET));
    }

    @Test
    public void samlInstallationsMaskPrivateKeys() {
        Fixture fixture = Fixture.saml();

        for (String providerId : SAML_TEXT_PROVIDERS) {
            String masked = fixture.generate(providerId, false);
            assertFalse(masked.contains(SIGNING_KEY), providerId + " leaks the signing key:\n" + masked);
            assertFalse(masked.contains(ENCRYPTION_KEY), providerId + " leaks the encryption key:\n" + masked);
            assertEquals(2, InstallationStubs.occurrences(masked, MASK), providerId + ":\n" + masked);
            assertTrue(masked.contains(SIGNING_CERT), providerId + " lost the certificate:\n" + masked);

            String full = fixture.generate(providerId, true);
            assertTrue(full.contains(SIGNING_KEY), providerId + ":\n" + full);
            assertTrue(full.contains(ENCRYPTION_KEY), providerId + ":\n" + full);
            assertTrue(full.contains(SIGNING_CERT), providerId);
            assertFalse(full.contains(MASK), providerId);
        }
    }

    @Test
    public void mellonArchiveMasksPrivateKey() throws IOException {
        Fixture fixture = Fixture.saml();

        Map<String, String> masked = unzip(fixture.response("mod-auth-mellon", false));
        for (Map.Entry<String, String> entry : masked.entrySet()) {
            String content = entry.getValue().replaceAll("\\s", "");
            assertFalse(content.contains(SIGNING_KEY), entry.getKey() + " leaks the signing key");
            assertFalse(content.contains(ENCRYPTION_KEY), entry.getKey() + " leaks the encryption key");
        }
        String privateKey = entry(masked, "client-private-key.pem");
        assertNotNull(privateKey, "the archive must still contain the private key file: " + masked.keySet());
        assertEquals("-----BEGIN PRIVATE KEY-----" + MASK + "-----END PRIVATE KEY-----", privateKey.replaceAll("[\\r\\n]", ""));
        assertEquals("-----BEGIN CERTIFICATE-----" + SIGNING_CERT + "-----END CERTIFICATE-----",
                entry(masked, "client-cert.pem").replaceAll("[\\r\\n]", ""));

        Map<String, String> full = unzip(fixture.response("mod-auth-mellon", true));
        assertEquals("-----BEGIN PRIVATE KEY-----" + SIGNING_KEY + "-----END PRIVATE KEY-----",
                entry(full, "client-private-key.pem").replaceAll("[\\r\\n]", ""));
        assertEquals(masked.keySet(), full.keySet());
    }

    private static String entry(Map<String, String> entries, String suffix) {
        return entries.entrySet().stream().filter(e -> e.getKey().endsWith(suffix)).map(Map.Entry::getValue)
                .findFirst().orElse(null);
    }

    private static Map<String, String> unzip(Response response) throws IOException {
        Map<String, String> entries = new LinkedHashMap<>();
        try (ZipInputStream zip = new ZipInputStream(new ByteArrayInputStream((byte[]) response.getEntity()))) {
            ZipEntry entry;
            while ((entry = zip.getNextEntry()) != null) {
                entries.put(entry.getName(), new String(zip.readAllBytes(), StandardCharsets.US_ASCII));
            }
        }
        return entries;
    }

    private static Map<String, Object> credentials(String json) throws IOException {
        Map<String, Object> installation = cast(JsonSerialization.readValue(json, Map.class));
        return cast(installation.get("credentials"));
    }

    @SuppressWarnings("unchecked")
    private static Map<String, Object> cast(Object value) {
        assertTrue(value instanceof Map, String.valueOf(value));
        return (Map<String, Object>) value;
    }

    private record Fixture(KeycloakSession session, RealmModel realm, ClientModel client,
            Map<String, ClientInstallationProvider> providers) {

        static Fixture oidc(String authenticator, Map<String, String> attributes) {
            Map<String, ClientModel> clients = new HashMap<>();
            RealmModel realm = InstallationStubs.realm(clients);
            ClientModel client = InstallationStubs.client(realm, CLIENT_ID, "openid-connect", authenticator, SECRET, attributes);
            clients.put(CLIENT_ID, client);
            return create(realm, client);
        }

        static Fixture saml() {
            Map<String, String> attributes = new HashMap<>();
            attributes.put(SamlConfigAttributes.SAML_CLIENT_SIGNATURE_ATTRIBUTE, "true");
            attributes.put(SamlConfigAttributes.SAML_ENCRYPT, "true");
            attributes.put(SamlConfigAttributes.SAML_SIGNING_PRIVATE_KEY, SIGNING_KEY);
            attributes.put(SamlConfigAttributes.SAML_SIGNING_CERTIFICATE_ATTRIBUTE, SIGNING_CERT);
            attributes.put(SamlConfigAttributes.SAML_ENCRYPTION_PRIVATE_KEY_ATTRIBUTE, ENCRYPTION_KEY);
            attributes.put(SamlConfigAttributes.SAML_ENCRYPTION_CERTIFICATE_ATTRIBUTE, ENCRYPTION_CERT);
            Map<String, ClientModel> clients = new HashMap<>();
            RealmModel realm = InstallationStubs.realm(clients);
            ClientModel client = InstallationStubs.client(realm, CLIENT_ID, "saml", "client-secret", SECRET, attributes);
            clients.put(CLIENT_ID, client);
            return create(realm, client);
        }

        private static Fixture create(RealmModel realm, ClientModel client) {
            Map<String, ClientInstallationProvider> providers = InstallationStubs.builtInInstallationProviders();
            KeycloakSession session = InstallationStubs.session(realm, InstallationStubs.builtInAuthenticators(), providers);
            return new Fixture(session, realm, client, providers);
        }

        Response response(String providerId, boolean includeSecrets) {
            return providers.get(providerId).generateInstallation(session, realm, client, InstallationStubs.BASE_URI, includeSecrets);
        }

        String generate(String providerId, boolean includeSecrets) {
            return InstallationStubs.text(response(providerId, includeSecrets));
        }
    }
}

package org.keycloak.services.managers;

import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

import org.keycloak.authentication.ClientAuthenticatorFactory;
import org.keycloak.common.Profile;
import org.keycloak.authentication.authenticators.client.ClientIdAndSecretAuthenticator;
import org.keycloak.models.ClientModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.protocol.InstallationStubs;
import org.keycloak.representations.idm.ComponentRepresentation;

import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * Secret declarations of a custom client authenticator, applied to the adapter configuration that
 * {@link ClientManager#toInstallationRepresentation} builds.
 */
public class AdapterSecretDeclarationsTest {

    private static final String MASK = ComponentRepresentation.SECRET_VALUE;
    private static final String AUTHENTICATOR_ID = "custom-token-authenticator";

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
    public void masksOnlyDeclaredEntries() {
        Map<String, Object> nested = Map.of("password", "nested-secret", "token", "public-token", "algorithm", "HS256");
        Map<String, Object> config = new LinkedHashMap<>();
        config.put("token", "top-secret");
        config.put("custom", nested);
        config.put("password", "public-password");
        config.put("secret", "public-secret");
        Map<String, Object> original = new LinkedHashMap<>(config);

        Map<String, Object> masked = credentials(config, Set.of("/token", "/custom/password"), false);

        assertEquals(MASK, masked.get("token"));
        assertEquals(Map.of("password", MASK, "token", "public-token", "algorithm", "HS256"), masked.get("custom"));
        assertEquals("public-password", masked.get("password"));
        assertEquals("public-secret", masked.get("secret"));
        assertEquals(List.copyOf(config.keySet()), List.copyOf(masked.keySet()));

        // the authenticator's own configuration is not modified
        assertEquals(original, config);
        assertSame(nested, config.get("custom"));
        assertEquals("nested-secret", nested.get("password"));

        // with secrets included, the configuration is returned as the authenticator built it
        assertEquals(original, credentials(config, Set.of("/token", "/custom/password"), true));
    }

    @Test
    public void sharedNestedMapsAreMaskedOnlyWhereDeclared() {
        Map<String, Object> shared = new LinkedHashMap<>();
        shared.put("password", "shared-secret");
        shared.put("algorithm", "HS256");
        Map<String, Object> config = new LinkedHashMap<>();
        config.put("sensitive", shared);
        config.put("public", shared);

        Map<String, Object> masked = credentials(config, Set.of("/sensitive/password"), false);

        Map<?, ?> sensitive = (Map<?, ?>) masked.get("sensitive");
        assertEquals(Map.of("password", MASK, "algorithm", "HS256"), sensitive);
        assertEquals(List.of("password", "algorithm"), List.copyOf(sensitive.keySet()));
        assertEquals(Map.of("password", "shared-secret", "algorithm", "HS256"), masked.get("public"));
        assertEquals("shared-secret", shared.get("password"));
    }

    @Test
    public void declaredEntriesAreMaskedWhole() {
        Map<String, Object> config = new LinkedHashMap<>();
        config.put("null", null);
        config.put("list", List.of("list-secret"));
        config.put("array", new String[]{"array-secret"});
        config.put("map", Map.of("password", "map-secret"));
        config.put("kept", "visible");
        assertEquals(Map.of("null", MASK, "list", MASK, "array", MASK, "map", MASK, "kept", "visible"),
                credentials(config, Set.of("/null", "/list", "/array", "/map"), false));

        // a declared entry hides everything below it, also when its children are declared too
        assertEquals(Map.of("custom", MASK), credentials(Map.of("custom", Map.of("password", "secret")),
                Set.of("/custom", "/custom/password"), false));
        assertEquals(Map.of("custom", MASK), credentials(Map.of("custom", List.of("secret")),
                Set.of("/custom", "/custom/0"), false));
    }

    @Test
    public void absentDeclaredEntriesAreIgnored() {
        Map<String, Object> config = new LinkedHashMap<>();
        config.put("custom", Map.of("algorithm", "HS256", "password", "secret"));
        assertEquals(Map.of("custom", Map.of("algorithm", "HS256", "password", MASK)),
                credentials(config, Set.of("/token", "/custom/password", "/custom/missing", "/absent/nested"), false));
        assertEquals(Map.of(), credentials(Map.of(), Set.of("/secret"), false));

        Map<String, Object> noSecrets = Map.of("secret", "not-declared", "custom", Map.of("password", "not-declared"));
        assertEquals(noSecrets, credentials(noSecrets, Set.of(), false));
    }

    @Test
    public void invalidDeclarationsAreRejected() {
        for (String path : List.of("", "secret", "#/secret", "/", "//secret", "/custom/", "/custom//password")) {
            assertThrows(IllegalArgumentException.class,
                    () -> credentials(Map.of("secret", "s3cr3t"), Set.of(path), false), "path '" + path + "'");
        }
        assertThrows(IllegalArgumentException.class,
                () -> credentials(Map.of("secret", "s3cr3t"), Collections.singleton(null), false));
        assertThrows(RuntimeException.class, () -> credentials(Map.of("secret", "s3cr3t"), null, false));

        for (Object value : List.of(List.of("secret"), new String[]{"secret"}, "secret")) {
            Map<String, Object> config = new LinkedHashMap<>();
            config.put("custom", value);
            assertThrows(IllegalArgumentException.class, () -> credentials(config, Set.of("/custom/0"), false),
                    "descending into " + value.getClass().getSimpleName());
        }
    }

    private static Map<String, Object> credentials(Map<String, Object> config, Set<String> secretPaths, boolean includeSecrets) {
        ClientAuthenticatorFactory authenticator = new ClientIdAndSecretAuthenticator() {
            @Override
            public String getId() {
                return AUTHENTICATOR_ID;
            }

            @Override
            public Map<String, Object> getAdapterConfiguration(KeycloakSession session, ClientModel client) {
                return config;
            }

            @Override
            public Set<String> getAdapterConfigurationSecretKeys() {
                return secretPaths;
            }
        };
        Map<String, ClientModel> clients = new HashMap<>();
        RealmModel realm = InstallationStubs.realm(clients);
        ClientModel client = InstallationStubs.client(realm, "inventory-app", "openid-connect", AUTHENTICATOR_ID,
                "unused-secret", Map.of());
        clients.put("inventory-app", client);
        KeycloakSession session = InstallationStubs.session(realm, List.of(authenticator), Map.of());

        ClientManager.InstallationAdapterConfig rep = new ClientManager(new RealmManager(session))
                .toInstallationRepresentation(realm, client, InstallationStubs.BASE_URI, includeSecrets);
        assertTrue(rep.getCredentials() != null, "no credentials in the installation");
        return rep.getCredentials();
    }
}

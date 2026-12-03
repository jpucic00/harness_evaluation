package org.keycloak.services.resources.admin;

import java.io.IOException;
import java.lang.reflect.Proxy;
import java.util.HashMap;
import java.util.Map;

import jakarta.ws.rs.ForbiddenException;
import jakarta.ws.rs.core.Response;

import org.keycloak.common.Profile;
import org.keycloak.events.EventBuilder;
import org.keycloak.events.admin.AdminEvent;
import org.keycloak.events.admin.AuthDetails;
import org.keycloak.models.ClientModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.protocol.InstallationStubs;
import org.keycloak.protocol.saml.SamlConfigAttributes;
import org.keycloak.representations.idm.ComponentRepresentation;
import org.keycloak.services.clientregistration.AdapterInstallationClientRegistrationProvider;
import org.keycloak.services.clientregistration.ClientRegistrationAuth;
import org.keycloak.services.resources.admin.fgap.AdminPermissionEvaluator;
import org.keycloak.util.JsonSerialization;

import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * The admin endpoint that downloads a client installation, and the client registration endpoint that returns
 * the adapter configuration, for an administrator who may only view the client and for one who may manage it.
 */
public class InstallationDownloadPermissionTest {

    private static final String MASK = ComponentRepresentation.SECRET_VALUE;
    private static final String OIDC_CLIENT = "billing-app";
    private static final String SAML_CLIENT = "billing-saml";
    private static final String SECRET = "planted-registration-secret-8e1b7a";
    private static final String SIGNING_KEY = "MIIEvQplantedAdminSigningKeyR7s8T9u0";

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
    public void viewOnlyAdminDownloadsMaskedInstallation() {
        Realm realm = new Realm();

        String oidc = InstallationStubs.text(realm.resource(OIDC_CLIENT, false).getInstallationProvider("keycloak-oidc-keycloak-json"));
        assertFalse(oidc.contains(SECRET), "view-only admin received the client secret:\n" + oidc);
        assertTrue(oidc.contains(MASK), oidc);
        assertTrue(oidc.contains(OIDC_CLIENT), oidc);

        String cli = InstallationStubs.text(realm.resource(OIDC_CLIENT, false).getInstallationProvider("keycloak-oidc-jboss-subsystem-cli"));
        assertFalse(cli.contains(SECRET), "view-only admin received the client secret:\n" + cli);

        String saml = InstallationStubs.text(realm.resource(SAML_CLIENT, false).getInstallationProvider("keycloak-saml"));
        assertFalse(saml.contains(SIGNING_KEY), "view-only admin received the private key:\n" + saml);
        assertTrue(saml.contains(MASK), saml);
    }

    @Test
    public void managingAdminDownloadsCompleteInstallation() {
        Realm realm = new Realm();

        String oidc = InstallationStubs.text(realm.resource(OIDC_CLIENT, true).getInstallationProvider("keycloak-oidc-keycloak-json"));
        assertTrue(oidc.contains(SECRET), "an admin who manages the client must get the secret:\n" + oidc);
        assertFalse(oidc.contains(MASK), oidc);

        String saml = InstallationStubs.text(realm.resource(SAML_CLIENT, true).getInstallationProvider("keycloak-saml"));
        assertTrue(saml.contains(SIGNING_KEY), saml);

        // the view-only download stays masked in the same realm
        String viewOnly = InstallationStubs.text(realm.resource(OIDC_CLIENT, false).getInstallationProvider("keycloak-oidc-jboss-subsystem"));
        assertFalse(viewOnly.contains(SECRET), viewOnly);
    }

    @Test
    public void clientRegistrationAdapterConfigMasksSecretForViewOnlyCaller() throws IOException {
        Realm realm = new Realm();

        String viewOnly = realm.registrationAdapterConfig(OIDC_CLIENT, true);
        assertFalse(viewOnly.contains(SECRET), "view-only caller received the client secret:\n" + viewOnly);
        assertTrue(viewOnly.contains(MASK), viewOnly);
        assertTrue(viewOnly.contains(OIDC_CLIENT), viewOnly);

        String full = realm.registrationAdapterConfig(OIDC_CLIENT, false);
        assertTrue(full.contains(SECRET), "a caller who may manage clients must get the secret:\n" + full);
    }

    private static final class Realm {
        private final Map<String, ClientModel> clients = new HashMap<>();
        private final RealmModel realm = InstallationStubs.realm(clients);
        private final KeycloakSession session;

        Realm() {
            clients.put(OIDC_CLIENT, InstallationStubs.client(realm, OIDC_CLIENT, "openid-connect", "client-secret", SECRET, Map.of()));
            Map<String, String> saml = new HashMap<>();
            saml.put(SamlConfigAttributes.SAML_CLIENT_SIGNATURE_ATTRIBUTE, "true");
            saml.put(SamlConfigAttributes.SAML_SIGNING_PRIVATE_KEY, SIGNING_KEY);
            saml.put(SamlConfigAttributes.SAML_SIGNING_CERTIFICATE_ATTRIBUTE, "MIICplantedAdminSigningCertificate");
            clients.put(SAML_CLIENT, InstallationStubs.client(realm, SAML_CLIENT, "saml", "client-secret", SECRET, saml));
            session = InstallationStubs.session(realm, InstallationStubs.builtInAuthenticators(),
                    InstallationStubs.builtInInstallationProviders());
        }

        ClientResource resource(String clientId, boolean manage) {
            AdminEvent event = new AdminEvent();
            event.setAuthDetails(new AuthDetails());
            AdminEventBuilder adminEvent = new AdminEventBuilder(realm, null, session, "127.0.0.1", event);
            AdminPermissionEvaluator auth = permissions(AdminPermissionEvaluator.class, manage);
            return new ClientResource(realm, auth, clients.get(clientId), session, adminEvent);
        }

        String registrationAdapterConfig(String clientId, boolean viewOnly) throws IOException {
            AdapterInstallationClientRegistrationProvider provider = new AdapterInstallationClientRegistrationProvider(session);
            provider.setEvent(new EventBuilder(realm, session) {
                @Override
                public void success() {
                }
            });
            provider.setAuth(new ClientRegistrationAuth(session, provider, null, "install") {
                @Override
                public void requireView(ClientModel client) {
                }

                @Override
                public void requireView(ClientModel client, boolean allowPublicClient) {
                }

                @Override
                public boolean isViewOnly() {
                    return viewOnly;
                }
            });
            Response response = provider.get(clientId);
            return JsonSerialization.writeValueAsString(response.getEntity());
        }
    }

    /**
     * An administrator who may view (and list) everything but change nothing, or one who may do everything.
     */
    private static <T> T permissions(Class<T> type, boolean manage) {
        return type.cast(Proxy.newProxyInstance(InstallationDownloadPermissionTest.class.getClassLoader(), new Class<?>[]{type},
                (proxy, method, args) -> {
                    String name = method.getName();
                    Class<?> returnType = method.getReturnType();
                    if (name.equals("equals") && args != null && args.length == 1) return proxy == args[0];
                    boolean readOnly = name.startsWith("canView") || name.startsWith("canList")
                            || name.startsWith("requireView") || name.startsWith("requireList");
                    if (returnType == boolean.class) {
                        return manage || readOnly;
                    }
                    if (returnType == void.class) {
                        if (!manage && !readOnly && name.startsWith("require")) {
                            throw new ForbiddenException("view-only administrator: " + name);
                        }
                        return null;
                    }
                    if (returnType.isInterface() && returnType.getName().startsWith("org.keycloak.services.resources.admin.")) {
                        return permissions(returnType, manage);
                    }
                    if (name.equals("hashCode")) return System.identityHashCode(proxy);
                    if (name.equals("toString")) return type.getSimpleName() + (manage ? " (manage)" : " (view only)");
                    return InstallationStubs.defaultValue(returnType);
                }));
    }
}

package org.keycloak.protocol;

import java.lang.reflect.Proxy;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.Collection;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.stream.Stream;

import jakarta.ws.rs.core.Response;

import org.keycloak.authentication.ClientAuthenticator;
import org.keycloak.authentication.ClientAuthenticatorFactory;
import org.keycloak.authentication.authenticators.client.AttestationBasedClientAuthenticator;
import org.keycloak.authentication.authenticators.client.ClientIdAndSecretAuthenticator;
import org.keycloak.authentication.authenticators.client.FederatedJWTClientAuthenticator;
import org.keycloak.authentication.authenticators.client.JWTClientAuthenticator;
import org.keycloak.authentication.authenticators.client.JWTClientSecretAuthenticator;
import org.keycloak.authentication.authenticators.client.X509ClientAuthenticator;
import org.keycloak.authorization.AuthorizationProvider;
import org.keycloak.authorization.store.ResourceServerStore;
import org.keycloak.common.Profile;
import org.keycloak.common.enums.SslRequired;
import org.keycloak.models.ClientModel;
import org.keycloak.models.KeycloakContext;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.KeycloakSessionFactory;
import org.keycloak.models.KeycloakUriInfo;
import org.keycloak.models.RealmModel;
import org.keycloak.models.cache.authorization.CachedStoreFactoryProvider;
import org.keycloak.protocol.docker.installation.DockerComposeYamlInstallationProvider;
import org.keycloak.protocol.docker.installation.DockerRegistryConfigFileInstallationProvider;
import org.keycloak.protocol.docker.installation.DockerVariableOverrideInstallationProvider;
import org.keycloak.protocol.oidc.installation.KeycloakOIDCClientInstallation;
import org.keycloak.protocol.oidc.installation.KeycloakOIDCJbossSubsystemClientCliInstallation;
import org.keycloak.protocol.oidc.installation.KeycloakOIDCJbossSubsystemClientInstallation;
import org.keycloak.protocol.saml.installation.KeycloakSamlClientInstallation;
import org.keycloak.protocol.saml.installation.KeycloakSamlSubsystemCliInstallation;
import org.keycloak.protocol.saml.installation.KeycloakSamlSubsystemInstallation;
import org.keycloak.protocol.saml.installation.ModAuthMellonClientInstallation;
import org.keycloak.protocol.saml.installation.SamlSPDescriptorClientInstallation;
import org.keycloak.urls.HostnameProvider;
import org.keycloak.urls.UrlType;

/**
 * Proxy-backed stand-ins for the session, realm and clients that the client installation code reads.
 * Every method without an answer returns a neutral default (false, 0, empty stream or collection, null).
 */
public final class InstallationStubs {

    public static final URI BASE_URI = URI.create("https://sso.example.test/");
    public static final String REALM_NAME = "installation-realm";

    private InstallationStubs() {
    }

    @FunctionalInterface
    public interface Answer {
        Object answer(Object[] args) throws Exception;
    }

    public static Map<String, Object> answers(Object... keyValues) {
        Map<String, Object> answers = new HashMap<>();
        for (int i = 0; i < keyValues.length; i += 2) {
            answers.put((String) keyValues[i], keyValues[i + 1]);
        }
        return answers;
    }

    public static <T> T stub(Class<T> type, Map<String, Object> answers) {
        return type.cast(Proxy.newProxyInstance(InstallationStubs.class.getClassLoader(), new Class<?>[]{type},
                (proxy, method, args) -> {
                    Object[] arguments = args == null ? new Object[0] : args;
                    String name = method.getName();
                    if (answers.containsKey(name)) {
                        Object answer = answers.get(name);
                        return answer instanceof Answer a ? a.answer(arguments) : answer;
                    }
                    switch (name) {
                        case "equals":
                            if (arguments.length == 1) return proxy == arguments[0];
                            break;
                        case "hashCode":
                            if (arguments.length == 0) return System.identityHashCode(proxy);
                            break;
                        case "toString":
                            if (arguments.length == 0) return type.getSimpleName() + " stub";
                            break;
                        default:
                            break;
                    }
                    return defaultValue(method.getReturnType());
                }));
    }

    public static Object defaultValue(Class<?> type) {
        if (type == boolean.class) return false;
        if (type == int.class) return 0;
        if (type == long.class) return 0L;
        if (type == double.class) return 0d;
        if (type == float.class) return 0f;
        if (type == short.class) return (short) 0;
        if (type == byte.class) return (byte) 0;
        if (type == char.class) return '\0';
        if (type == Stream.class) return Stream.empty();
        if (type == Set.class) return Set.of();
        if (type == List.class || type == Collection.class) return List.of();
        if (type == Map.class) return Map.of();
        if (type == Optional.class) return Optional.empty();
        return null;
    }

    /** Creates a Profile when none exists; returns whether it did, so the caller can reset it. */
    public static boolean ensureProfile() {
        if (Profile.getInstance() == null) {
            Profile.defaults();
            return true;
        }
        return false;
    }

    public static Map<String, ClientInstallationProvider> builtInInstallationProviders() {
        Map<String, ClientInstallationProvider> providers = new LinkedHashMap<>();
        for (ClientInstallationProvider provider : List.of(
                new KeycloakOIDCClientInstallation(),
                new KeycloakOIDCJbossSubsystemClientInstallation(),
                new KeycloakOIDCJbossSubsystemClientCliInstallation(),
                new KeycloakSamlClientInstallation(),
                new KeycloakSamlSubsystemInstallation(),
                new KeycloakSamlSubsystemCliInstallation(),
                new ModAuthMellonClientInstallation(),
                new SamlSPDescriptorClientInstallation(),
                new DockerComposeYamlInstallationProvider(),
                new DockerRegistryConfigFileInstallationProvider(),
                new DockerVariableOverrideInstallationProvider())) {
            providers.put(provider.getId(), provider);
        }
        return providers;
    }

    public static List<ClientAuthenticatorFactory> builtInAuthenticators() {
        return List.of(
                new ClientIdAndSecretAuthenticator(),
                new JWTClientSecretAuthenticator(),
                new JWTClientAuthenticator(),
                new X509ClientAuthenticator(),
                new FederatedJWTClientAuthenticator(),
                new AttestationBasedClientAuthenticator());
    }

    public static RealmModel realm(Map<String, ClientModel> clientsByClientId) {
        return stub(RealmModel.class, answers(
                "getId", "installation-realm-id",
                "getName", REALM_NAME,
                "getSslRequired", SslRequired.EXTERNAL,
                "getClientByClientId", (Answer) args -> clientsByClientId.get((String) args[0]),
                "getClientById", (Answer) args -> clientsByClientId.values().stream()
                        .filter(c -> c.getId().equals(args[0])).findFirst().orElse(null)));
    }

    public static ClientModel client(RealmModel realm, String clientId, String protocol, String authenticatorType,
            String secret, Map<String, String> attributes) {
        return stub(ClientModel.class, answers(
                "getId", clientId + "-id",
                "getClientId", clientId,
                "getName", clientId,
                "getProtocol", protocol,
                "getClientAuthenticatorType", authenticatorType,
                "getSecret", secret,
                "getAttribute", (Answer) args -> attributes.get((String) args[0]),
                "getAttributes", new HashMap<>(attributes),
                "getRealm", realm,
                "isEnabled", true,
                "isPublicClient", false,
                "isBearerOnly", false,
                "isStandardFlowEnabled", true));
    }

    public static KeycloakSession session(RealmModel realm, List<? extends ClientAuthenticatorFactory> authenticators,
            Map<String, ClientInstallationProvider> installations) {
        Map<String, ClientAuthenticatorFactory> authenticatorsById = new LinkedHashMap<>();
        authenticators.forEach(a -> authenticatorsById.put(a.getId(), a));
        KeycloakSession[] self = new KeycloakSession[1];
        KeycloakUriInfo[] uriInfo = new KeycloakUriInfo[1];

        HostnameProvider hostname = stub(HostnameProvider.class, answers("getBaseUri", BASE_URI));
        Answer uri = args -> {
            if (uriInfo[0] == null) {
                uriInfo[0] = new KeycloakUriInfo(self[0], UrlType.FRONTEND, null);
            }
            return uriInfo[0];
        };
        KeycloakContext context = stub(KeycloakContext.class, answers(
                "getUri", uri,
                "getRealm", realm));
        KeycloakSessionFactory factory = stub(KeycloakSessionFactory.class, answers(
                "getProviderFactory", (Answer) args -> args.length >= 2 && args[0] == ClientAuthenticator.class
                        ? authenticatorsById.get((String) args[1]) : null,
                "getProviderFactoriesStream", (Answer) args -> args[0] == ClientAuthenticator.class
                        ? authenticatorsById.values().stream() : Stream.empty()));
        self[0] = stub(KeycloakSession.class, answers(
                "getKeycloakSessionFactory", factory,
                "getContext", context,
                "getProvider", (Answer) args -> {
                    Class<?> type = (Class<?>) args[0];
                    if (args.length == 2 && args[1] instanceof String id) {
                        if (type == ClientInstallationProvider.class) return installations.get(id);
                        if (type == ClientAuthenticator.class) return authenticatorsById.get(id);
                        return null;
                    }
                    if (args.length != 1) return null;
                    if (type == HostnameProvider.class) return hostname;
                    if (type == AuthorizationProvider.class) return new AuthorizationProvider(self[0], realm, null);
                    if (type == CachedStoreFactoryProvider.class) {
                        return stub(CachedStoreFactoryProvider.class, answers(
                                "getResourceServerStore", stub(ResourceServerStore.class, answers())));
                    }
                    return null;
                }));
        return self[0];
    }

    public static String text(Response response) {
        Object entity = response.getEntity();
        if (entity instanceof byte[] bytes) {
            return new String(bytes, StandardCharsets.ISO_8859_1);
        }
        return String.valueOf(entity);
    }

    public static int occurrences(String text, String needle) {
        int count = 0;
        for (int i = text.indexOf(needle); i >= 0; i = text.indexOf(needle, i + needle.length())) {
            count++;
        }
        return count;
    }
}

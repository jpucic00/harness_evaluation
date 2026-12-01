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
package org.keycloak.protocol.oidc.mappers;

import java.lang.reflect.Proxy;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collection;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.function.Supplier;
import java.util.stream.Stream;

import org.keycloak.models.GroupModel;
import org.keycloak.models.ProtocolMapperModel;
import org.keycloak.models.UserModel;
import org.keycloak.models.UserSessionModel;
import org.keycloak.protocol.oidc.OIDCLoginProtocol;
import org.keycloak.representations.IDToken;

import org.hamcrest.MatcherAssert;
import org.hamcrest.Matchers;
import org.junit.Assert;
import org.junit.Test;

/**
 * Unit tests for {@link GroupMembershipMapper}.
 */
public class GroupMembershipMapperTest {

    private static ProtocolMapperModel createMappingModel() {
        Map<String, String> config = new HashMap<>();
        config.put(OIDCAttributeMapperHelper.TOKEN_CLAIM_NAME, "groups");
        config.put("full.path", "false");
        return createMappingModel(config);
    }

    /**
     * A model as the cache holds it: id, protocol and mapper type set, like a stored Group Membership mapper.
     */
    private static ProtocolMapperModel createMappingModel(Map<String, String> config) {
        ProtocolMapperModel mappingModel = new ProtocolMapperModel();
        mappingModel.setId(UUID.randomUUID().toString());
        mappingModel.setName("group membership");
        mappingModel.setProtocol(OIDCLoginProtocol.LOGIN_PROTOCOL);
        mappingModel.setProtocolMapper(GroupMembershipMapper.PROVIDER_ID);
        mappingModel.setConfig(config);
        return mappingModel;
    }

    /**
     * Creates a stub of the given interface that returns the supplied values for the matching method names,
     * and neutral defaults (null, false, 0) for everything else. Supplier values are invoked per call so
     * that one-shot objects like streams can be produced fresh on every invocation.
     */
    @SuppressWarnings("unchecked")
    private static <T> T stub(Class<T> type, Map<String, Object> methodReturns) {
        return (T) Proxy.newProxyInstance(GroupMembershipMapperTest.class.getClassLoader(), new Class<?>[] {type},
            (proxy, method, args) -> {
                switch (method.getName()) {
                    case "hashCode":
                        return System.identityHashCode(proxy);
                    case "equals":
                        return proxy == args[0];
                    case "toString":
                        return "Stub of " + type.getSimpleName();
                }
                Object returnValue = methodReturns.get(method.getName());
                if (returnValue instanceof Supplier) {
                    returnValue = ((Supplier<?>) returnValue).get();
                }
                if (returnValue != null) {
                    return returnValue;
                }
                Class<?> returnType = method.getReturnType();
                if (returnType == boolean.class) {
                    return Boolean.FALSE;
                }
                if (returnType == int.class) {
                    return 0;
                }
                if (returnType == long.class) {
                    return 0L;
                }
                return null;
            });
    }

    private static UserSessionModel createUserSessionWithGroups(String... groupNames) {
        List<String> names = Arrays.asList(groupNames);
        Map<String, Object> userReturns = Collections.singletonMap("getGroupsStream",
            (Supplier<Stream<GroupModel>>) () -> names.stream()
                .map(name -> stub(GroupModel.class, Collections.singletonMap("getName", name))));
        UserModel user = stub(UserModel.class, userReturns);
        Map<String, Object> sessionReturns = Collections.singletonMap("getUser", user);
        return stub(UserSessionModel.class, sessionReturns);
    }

    @Test
    public void testSetClaimMapsGroupsWithoutMutatingTheMappingModel() {
        ProtocolMapperModel mappingModel = createMappingModel();
        UserSessionModel userSession = createUserSessionWithGroups("admins", "developers");
        GroupMembershipMapper mapper = new GroupMembershipMapper();

        IDToken token = new IDToken();
        mapper.setClaim(token, mappingModel, userSession);

        MatcherAssert.assertThat(token.getOtherClaims().get("groups"), Matchers.equalTo(Arrays.asList("admins", "developers")));
        // the mapper forces multivalued on a copy of the model and must leave the shared, cached config untouched
        MatcherAssert.assertThat(mappingModel.getConfig(), Matchers.not(Matchers.hasKey("multivalued")));
    }

    @Test
    public void testSetClaimCanBeRepeatedlyInvokedWithTheSameMappingModel() {
        ProtocolMapperModel mappingModel = createMappingModel();
        UserSessionModel userSession = createUserSessionWithGroups("admins");
        GroupMembershipMapper mapper = new GroupMembershipMapper();

        IDToken firstToken = new IDToken();
        mapper.setClaim(firstToken, mappingModel, userSession);

        // simulate the cached mapping model being reused for the next token issuance
        IDToken secondToken = new IDToken();
        mapper.setClaim(secondToken, mappingModel, userSession);

        MatcherAssert.assertThat(secondToken.getOtherClaims().get("groups"), Matchers.equalTo(Collections.singletonList("admins")));
        MatcherAssert.assertThat(mappingModel.getConfig(), Matchers.not(Matchers.hasKey("multivalued")));
    }

    private static Map<String, String> copyOfConfig(ProtocolMapperModel mappingModel) {
        return new HashMap<>(mappingModel.getConfig());
    }

    @Test
    public void testSingleGroupIsStillIssuedAsArrayAndConfigIsUnchanged() {
        ProtocolMapperModel mappingModel = createMappingModel();
        Map<String, String> configBefore = copyOfConfig(mappingModel);
        UserSessionModel userSession = createUserSessionWithGroups("admins");
        GroupMembershipMapper mapper = new GroupMembershipMapper();

        IDToken token = new IDToken();
        mapper.setClaim(token, mappingModel, userSession);

        // a single group is still issued as a JSON array, as it always was
        MatcherAssert.assertThat(token.getOtherClaims().get("groups"), Matchers.instanceOf(List.class));
        MatcherAssert.assertThat(token.getOtherClaims().get("groups"), Matchers.equalTo(Collections.singletonList("admins")));
        MatcherAssert.assertThat(mappingModel.getConfig(), Matchers.equalTo(configBefore));
    }

    @Test
    public void testReadOnlyMapperConfigIsEnoughToIssueTheGroupsClaim() {
        Map<String, String> config = new HashMap<>();
        config.put(OIDCAttributeMapperHelper.TOKEN_CLAIM_NAME, "groups");
        config.put("full.path", "false");
        Map<String, String> readOnlyConfig = Collections.unmodifiableMap(config);
        ProtocolMapperModel mappingModel = createMappingModel(readOnlyConfig);
        UserSessionModel userSession = createUserSessionWithGroups("admins", "developers");
        GroupMembershipMapper mapper = new GroupMembershipMapper();

        // the shared mapper model must only be read while a token is issued, so a read-only config works
        for (int i = 0; i < 3; i++) {
            IDToken token = new IDToken();
            mapper.setClaim(token, mappingModel, userSession);
            MatcherAssert.assertThat(token.getOtherClaims().get("groups"), Matchers.equalTo(Arrays.asList("admins", "developers")));
        }

        Assert.assertSame(readOnlyConfig, mappingModel.getConfig());
        MatcherAssert.assertThat(config.keySet(), Matchers.containsInAnyOrder(OIDCAttributeMapperHelper.TOKEN_CLAIM_NAME, "full.path"));
    }

    @Test
    public void testSingleValuedSettingIsKeptInConfigAndGroupsStayAnArray() {
        ProtocolMapperModel mappingModel = createMappingModel();
        mappingModel.getConfig().put("multivalued", "false");
        Map<String, String> configBefore = copyOfConfig(mappingModel);
        UserSessionModel userSession = createUserSessionWithGroups("admins", "developers");
        GroupMembershipMapper mapper = new GroupMembershipMapper();

        IDToken token = new IDToken();
        mapper.setClaim(token, mappingModel, userSession);

        // the mapper always issues all groups, whatever the stored config says
        MatcherAssert.assertThat(token.getOtherClaims().get("groups"), Matchers.equalTo(Arrays.asList("admins", "developers")));
        MatcherAssert.assertThat(mappingModel.getConfig(), Matchers.equalTo(configBefore));
        MatcherAssert.assertThat(mappingModel.getConfig().get("multivalued"), Matchers.equalTo("false"));
    }

    @Test
    public void testNestedClaimNameAndUserWithoutGroupsKeepConfigUnchanged() {
        ProtocolMapperModel mappingModel = createMappingModel();
        mappingModel.getConfig().put(OIDCAttributeMapperHelper.TOKEN_CLAIM_NAME, "membership.groups");
        Map<String, String> configBefore = copyOfConfig(mappingModel);
        // one mapper instance serves the models of every client, so first map another client's model
        GroupMembershipMapper mapper = new GroupMembershipMapper();
        IDToken otherClientToken = new IDToken();
        mapper.setClaim(otherClientToken, createMappingModel(), createUserSessionWithGroups("operators"));
        MatcherAssert.assertThat(otherClientToken.getOtherClaims().get("groups"), Matchers.equalTo(Collections.singletonList("operators")));

        IDToken token = new IDToken();
        mapper.setClaim(token, mappingModel, createUserSessionWithGroups("admins", "developers"));

        MatcherAssert.assertThat(token.getOtherClaims(), Matchers.not(Matchers.hasKey("groups")));
        Object membership = token.getOtherClaims().get("membership");
        MatcherAssert.assertThat(membership, Matchers.instanceOf(Map.class));
        MatcherAssert.assertThat(((Map<?, ?>) membership).get("groups"), Matchers.equalTo(Arrays.asList("admins", "developers")));
        MatcherAssert.assertThat(mappingModel.getConfig(), Matchers.equalTo(configBefore));

        // a user without groups gets no claim at all
        IDToken emptyToken = new IDToken();
        mapper.setClaim(emptyToken, mappingModel, createUserSessionWithGroups());

        MatcherAssert.assertThat(emptyToken.getOtherClaims(), Matchers.not(Matchers.hasKey("membership")));
        MatcherAssert.assertThat(mappingModel.getConfig(), Matchers.equalTo(configBefore));
    }

    @Test
    public void testGroupsAreMergedIntoAnExistingClaimAndConfigIsUnchanged() {
        ProtocolMapperModel mappingModel = createMappingModel();
        Map<String, String> configBefore = copyOfConfig(mappingModel);
        GroupMembershipMapper mapper = new GroupMembershipMapper();

        // another mapper of the same client already issued a "groups" claim
        IDToken token = new IDToken();
        token.getOtherClaims().put("groups", new ArrayList<>(Collections.singletonList("operators")));
        mapper.setClaim(token, mappingModel, createUserSessionWithGroups("admins", "developers"));

        Object groups = token.getOtherClaims().get("groups");
        MatcherAssert.assertThat(groups, Matchers.instanceOf(Collection.class));
        MatcherAssert.assertThat(((Collection<?>) groups).size(), Matchers.equalTo(3));
        MatcherAssert.assertThat(new HashSet<Object>((Collection<?>) groups),
            Matchers.equalTo(new HashSet<Object>(Arrays.asList("operators", "admins", "developers"))));
        MatcherAssert.assertThat(mappingModel.getConfig(), Matchers.equalTo(configBefore));
    }
}

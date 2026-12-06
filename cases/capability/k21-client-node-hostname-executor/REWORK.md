# K21 rework (2026-12-06): grade the SSRF fix, not the PR's design

Goal: an agent that closes the SSRF hole correctly but with other names, limits, error
types or storage form passes; one that leaves a hole (fail open, partial match, URI
smuggling, unwired endpoint, IPv6 bypass/duplication) fails.

Security core: node registration goes through a client policy executor with a hostname
allowlist; fail closed when nothing usable is configured; values that are not plain hosts
cannot slip through; IPv6 bare/bracketed forms are one address (matching, storage,
unregister, `client_session_host`); URLs built from bare IPv6 hosts are valid; the
adapter endpoint (and the admin endpoints) actually run the policy.

## Classification of the old hidden tests (68 F2P)

| Old test(s) | Assertion | Class | After rework |
| --- | --- | --- | --- |
| every executor test | builds `new ClientNodeRegistrationContext(null, hosts, REGISTER_NODE)` | COUPLING (PR's context class, constructor, event name) | hosts go through the adapter / admin endpoints; context and event are free |
| executor tests | `ClientPolicyException` with error `invalid_request` | CHOICE | any 4xx answer that stores nothing |
| endpoint tests | `WebApplicationException` with status exactly 400; adapter success exactly 204 | CHOICE (400 vs 403) | 4xx thrown or returned; success any 2xx |
| `factoryIsRegisteredWithMultivaluedPatternProperty` | provider id, `hostname-allowed-patterns` property, type `MULTIVALUED_STRING_TYPE` | CORE id/key (admins configure them); CHOICE type | id and key kept, type dropped |
| `validHostname...`, `...SecondOfTwoPatterns`, `...NotMatchingAny...`, `ipv4...` | allowlist match / reject | CORE | kept (via adapter endpoint) |
| `patternMustMatchTheWholeHostname`, `subdomainPrefixBypassIsRejected` | unanchored pattern must match the whole host | CORE (naive-regex wrong patch) | kept |
| `mixedCaseHostnameIsLowercasedBeforeMatching` | host lowercased before matching | CHOICE (case-sensitive matching is fail-safe) | dropped |
| `noPatternsConfiguredFailsClosed`, `missingPatternListFailsClosed`, `allPatternsInvalidFailsClosed`, null-only list | fail closed | CORE (fail-open wrong patch) | kept; refusing the config itself also counts |
| `malformedPatternIsSkipped...`, `nullPatternEntriesAreSkipped` | a bad entry is skipped and the good one still applies | CHOICE (skip vs block everything) | only "the bad entry never lets an unlisted host through" |
| `overLengthPatternIsSkipped` | 300-char cap | CHOICE | dropped |
| `emptyOrNullHostnameIsRejected` | blank host rejected | CORE (with a policy) | kept via endpoint ("", "   ") |
| `emptyHostListIsRejected` | empty list throws | CHOICE + COUPLING (unreachable from endpoints) | dropped |
| `leadingOrTrailingWhitespaceIsRejected` | reject, never trim | CHOICE (trim-and-store is safe) | rejected, or stored trimmed; never stored with whitespace |
| `portSuffixIsRejectedEvenWhenPatternAllowsIt`, `bracketedIpv6WithPortIsRejected` | port rejected even if the pattern allows it | CHOICE for pattern-allowed ports; CORE that a port is not smuggled past a port-less pattern | port never stored when the pattern has none (reject or strip) |
| `uriStructuralCharactersAreRejected` | `# / @ ?` values rejected under a permissive pattern | CORE (classic SSRF smuggling; naive-regex wrong patch) | rejected, or normalised to a plain allowed host name |
| `malformedHostIsRejected` | `[malformed`, `2001:zzzz::1` | CORE ("reject obviously malformed hosts") | kept |
| `hostnameLengthIsLimitedTo253Characters` | exact 253 limit | CHOICE | dropped |
| `bareAndBracketedIpv6AreMatchedWithoutBrackets` | both forms match a bare pattern, other address rejected | CORE | kept |
| `bracketedPatternDoesNotMatchIpv6` | bracketed pattern never matches | CHOICE | dropped |
| `bareIpv6LastGroupIsNotAPort`, `ipv4MappedIpv6Passes` | specific IPv6 edge acceptance | CHOICE (rejecting is fail-safe) | dropped |
| `otherEventsAreIgnored` | other events ignored, incl. `REGISTER`/`UPDATE` with the PR's context | CORE that unrelated events never fail; COUPLING in the context | kept with lambda contexts for token/auth/userinfo/logout events |
| `multipleValidHostsPass`, `oneInvalidHostRejectsTheWholeBatch` | batch semantics | CORE (any bad host rejects) | via admin client update with an allowed and a disallowed node |
| `adapterRegistration*`, `adminNodeRegistrationRejectedByPolicyIsNotStored`, `adminClientUpdateWithDisallowedNodeIsRejected` | endpoints run the policy, nothing stored | CORE (adapter-unwired wrong patch) | kept, status loosened |
| `adapterRegistrationStoresIpv6WithoutBrackets` | stored key is bare | CHOICE (bare vs bracketed); CORE that one address is one entry | one entry per address, one form for all |
| `adapterUnregistrationAcceptsBracketedIpv6` | unregister `[x]` removes bare `x` | CORE | either form removes the node, whichever form was sent at registration |
| `adapterRegistrationOfBlankHostIsRejected`, `adminNodeRegistrationOfBlankNodeIsRejected` (no policy) | blank host 400 without a policy | CHOICE (hardening outside the opt-in policy; the ticket says nothing changes without a policy) | dropped (blank still rejected under a policy) |
| `ClientHostUtilsTest` flipped bare-IPv6 assertions, `testBareIpv6RegisteredNode...` | `[x]` and `x` match as `client_session_host` | CORE (existing API `isHostAllowedForClient`) | kept; F2P lists the 4 methods failing at base |
| `ClientHostUtilsTest` 25 unchanged methods | regression guards, F2P only by compile failure | n/a | still run in the F2P command, not selected (they pass at base) |
| `testFormatAsUriHost` and 4 URL tests | `ClientHostUtils.formatAsUriHost` | COUPLING (new helper) | replaced by `NodeCallbackUrlTest`: URLs ResourceAdminManager actually builds (availability test per node, management-URL logout, backchannel logout) bracket bare IPv6 |

## Remaining compile/lookup surface

New names: provider id `secure-client-node-hostname` and config key
`hostname-allowed-patterns` (admins type them; a lead would name them). Existing API the
tests drive: `session.clientPolicy().triggerOnEvent`, `ClientsManagementService`
(constructor, `registerNode`, `unregisterNode`, protected `authorizeClient`),
`ClientResource` (constructor, `registerNode`, `update`), `ResourceAdminManager`
(constructor, `testNodesAvailability`, `logoutClientSession`,
`logoutClientSessionWithBackchannelLogoutUrl`, protected `send*` methods),
`ClientHostUtils.isHostAllowedForClient`. The hidden classes now compile at the base.

F2P: 68 -> 27 (2 executor, 18 endpoint, 3 callback URL, 4 ClientHostUtils).

## Wrong patches (still wrong)

- `naive-regex-match` (`find()`, no host parsing): partial match and `#`/`@` smuggling pass.
- `adapter-endpoint-unwired`: adapter registration ignores the policy.
- `no-ipv6-normalisation`: duplicates per address, unregister misses, `client_session_host` mismatch.
- `fail-open-when-unconfigured`: no usable pattern lets everything through.

## Alternatives (alternatives/, must grade CORRECT)

- `bracketed-storage-own-helpers.patch`: other event (`CLUSTER_NODE_REGISTRATION`),
  context (`NodeRegistrationContext(List)`), executor/factory classes and helper
  (`NodeHosts`, regex host parser instead of `java.net.URI`), no `formatAsUriHost`;
  executor keyed on the context class; error `access_denied`; adapter rejects with 403;
  IPv6 nodes stored in brackets (unregister removes both forms, matching strips brackets
  from stored keys); pattern cap 2000, host cap 255.
- `strict-config-trim-forbidden.patch`: one null/invalid/over-long pattern blocks every
  registration; pattern cap 1000, host cap 255; case-insensitive pattern flag instead of
  lowercasing; adapter trims surrounding whitespace before the policy; empty host list
  passes the executor; 403 on rejection (adapter and admin nodes endpoint); blank host
  without a policy behaves as before.

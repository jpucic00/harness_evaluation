# K6 rework (2026-12-06): grade the behaviour, not the PR's design

Goal: an agent that fixes the bug correctly but differently from keycloak/keycloak#53928
passes; one that fixes it wrongly or partly fails.

## Assertion classification (before the rework)

| Test (all F2P unless noted) | Assertion | Class | After rework |
| --- | --- | --- | --- |
| core abstract, `verifiesExactLengthSignature` (not graded) | signer output has the algorithm's length and verifies | CORE | unchanged |
| every F2P method | the exact-length signature still verifies (`assertTrue`) | CORE (guard against "always false") | unchanged |
| `rejectsSignatureWithTrailingBytes`, `*RejectsAppendedBytes` | +1, +junk, signature repeated: `assertFalse(verify(...))` | CORE that it is not accepted; CHOICE that the result is `false` rather than an exception | `assertRejected`: false or `VerificationException` |
| `rejectsTruncatedSignature`, `*RejectsShortSignatures` | -1, half, empty: `assertFalse(verify(...))` | CHOICE (`false` vs exception); CORE part: the outcome is a deliberate rejection, not the array-index crash the issue reports | `assertRejected`: false or `VerificationException`, but not one wrapping an index/null/negative-size crash |
| services class | drives `ServerECDSASignatureVerifierContext` and `ClientECDSASignatureVerifierContext` | CORE (realm tokens and client assertions are named in the issue; both contexts carry their own `verify`) | unchanged |
| test class names, `CryptoInitRule`, `KeyWrapper`, `JWSInput`, verifier constructors | compile surface | no COUPLING: every production name the tests use existed before the PR | unchanged |

## Throw vs false: evidence from the callers

`SignatureVerifierContext.verify` declares `throws VerificationException`, and all three
ECDSA contexts already wrap any exception in it. Every caller treats that exception as a
failed verification:

- `TokenVerifier.verifySignature` (access/refresh/ID tokens, introspection, userinfo,
  DPoP, login actions, client registration tokens via `verifierContext`): catches
  `Exception` and rethrows `VerificationException`; even a `false` result is turned into
  the same `VerificationException`, so callers cannot tell the two apart.
- `DefaultTokenManager.decode` / `decodeClientJWT` (client assertions via
  `JWTClientAuthenticator` and `JWTClientSecretAuthenticator`): `catch (Exception)` ->
  `null` -> "Signature on JWT token failed validation" -> 400 `invalid_client`.
- `ECDSAProvider.verify`, `OIDCIdentityProvider`, `SpiffeIdentityProvider`,
  `KubernetesIdentityProvider`, `JWTAuthorizationGrantIdentityProvider`: `catch
  (Exception)` -> `false`.
- `AttestationBasedClientAuthenticator`: `catch (Exception)` -> 400
  `invalid_client_attestation`. `JwsToken` (SD-JWT): rethrows `VerificationException`.
- `JwtProofValidator.validateProof` (OID4VC): catches only `JWSInputException |
  VerificationException | IOException` -> `VCIssuerException(INVALID_PROOF)` -> 400. An
  unchecked exception escapes here and `OID4VCIssuerEndpoint.validateProofs` (catches only
  `VCIssuerException`) turns it into a 500.

Verdict: throwing `VerificationException` (directly or by an `IOException` from the
DER conversion that the contexts wrap) is a clean rejection everywhere and does not
bypass verification, so it is an acceptable alternative. Throwing an unchecked exception
is wrong (500 on the OID4VC proof path). Note that the unfixed code already throws
`VerificationException` for short signatures, but only because the conversion crashes
with `ArrayIndexOutOfBoundsException`; the issue calls that an internal error, so the
tests reject a `VerificationException` whose cause chain holds an
`IndexOutOfBoundsException`, `NegativeArraySizeException` or `NullPointerException`.
That keeps the short-signature tests fail-to-pass and keeps "fix only longer
signatures" wrong.

## Patches

Alternatives (correct; admission with them appended to `grade.wrong_patches` failed only
with "the wrong patch is graded C" for each of them; not in `grade.wrong_patches`):

- `alternatives/conversion-throws.patch` (was `wrong/`): only the length check in
  `ECDSAAlgorithm.concatenatedRSToASN1DER`, throwing `IOException`. All three contexts
  call it, so every path rejects with `VerificationException`. One choke point. It was in
  `wrong/` only because the old tests demanded `false`.
- `alternatives/provider-throws.patch` (new): the pilot agent's approach; each crypto
  provider's `concatenatedRSToASN1DER` (default, Elytron, FIPS) throws `IOException` on a
  wrong length.

Wrong (must fail):

- `wrong/longer-only.patch`: `false` only for longer signatures in all three contexts;
  short ones still crash with an array index error -> truncated/short tests fail.
- `wrong/core-context-only.patch` (unchanged): `false` in core's context only; the server
  and client contexts still accept appended bytes.
- `wrong/default-provider-only.patch` (new): length check only in the BouncyCastle
  provider; Elytron still accepts appended bytes.
- `wrong/unchecked-throw.patch` (new): all three contexts throw
  `IllegalArgumentException` before their `try`; it escapes `verify` (500 on the OID4VC
  path).

## Known limits

- A fix placed only upstream of the verifiers (e.g. in `JWSInput` parsing or
  `TokenVerifier`) fails: the tests call the verifier contexts directly. That is CORE:
  the contexts are the public verification SPI (SD-JWT, OID4VC and the auth-session
  signature pass raw bytes), and the issue is that the verifiers accept the signature.
- FIPS provider not tested (FIPS setup); `provider-throws` edits it but only the default
  and Elytron providers are exercised.

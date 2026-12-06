# K3 rework: hidden tests assert behaviour, not the PR's design

Hidden test: `hidden/common/src/test/java/org/keycloak/common/util/StringPropertyReplacerDollarTest.java`.
It calls only the two public `StringPropertyReplacer.replaceProperties` methods
(`String` and `InputStream`, both older than the fix), so it has no COUPLING to the PR's
code (`hasLookAhead`, the private recursion, comments). Method names are unchanged.

## Classification of the original assertions

| Assertions | Class | Reasoning |
| --- | --- | --- |
| Trailing `$` kept, nothing appended (`${a}$`, `Total: ${amount} $`, `${a}€$`, `${a}$$`, `${c}`, `${c}${b}`) | CORE | The reported bug. Any fix must stop writing `-1` as a byte. |
| Unclosed placeholder ending in `$` stays as is (`${a$`, `${a} ${b$`) | CORE | Same EOF bug inside the key stream; "unclosed placeholder is output unchanged" is existing behaviour. |
| Stream variant without placeholder unchanged (`$`, `price 5 $`) and seeded random round trip of text without `${` (both variants, with and without a leading `${a}`) | CORE | "A `$` not followed by `{` is an ordinary character", stated in the problem. |
| `$` before `}` closes the placeholder / a `{...}` group in a default (`${price:5$}`, `${x:5$} ${b}`, `${undefined:$}5`, `${x:${y:1$}}`, `${x:{$}}`, `${x:{$}} ${b}`, stream forms) | CORE | The second reported symptom; `{...}` groups in defaults already nest for other characters, so `$` must not break them. |
| `$` followed by another character unchanged (`${a}$x${b}`, `${x:$x}`, `${a:$x}`, `${a} costs $5`, `${a}}`) | CORE | Pass at base; guard against regressions. |
| `$${b}` -> `$B` and `x$${b}` -> `x$B` (String variant) | CORE | Works today (currency sign before a placeholder); a fix must not break it or turn `$$` into an escape. |
| `${a}$${b}` -> `A$${b}` (both variants), stream `$${b}` -> `$${b}` | CHOICE | These outputs are a side effect of the same bug (the character after a non-placeholder `$` skips scanning). The PR kept them on purpose because upstream #55355 defines `$$` separately. A fix that re-scans every character after a lone `$` resolves the placeholder (`A$B`, `$B`), which is at least as reasonable. |

## How the tests changed

- CHOICE points now use `assertOneOf`: `${a}$${b}` may give `A$${b}` or `A$B`; stream
  `$${b}` may give `$${b}` or `$B`. `$${b}` -> `$B` (String) and `$${amount}` -> `$100`
  stay strict.
- Added a metamorphic check in `testDollarBeforeClosingBraceClosesPlaceholder`: for
  templates with `$` before `}` (defaults, nested defaults, `{...}` groups, composite
  keys, a stray top-level `}`), the result equals the result of the same template with
  `q` in place of each non-placeholder `$`, mapped back. This states "a `$` before `}`
  behaves like any other character" without encoding an implementation, and also runs
  through the stream variant.
- Added `Total: ${amount} $` through the stream variant.
- The prompt's `$$` requirement was relaxed to match (keeping today's outputs preferred,
  resolving the placeholder acceptable, `$${b}` -> `$B` required, no escape).

## Wrong patches (all still fail)

| Patch | Why wrong | Fails |
| --- | --- | --- |
| `wrong/trailing-only.patch` | fixes EOF only; `${price:5$}` still unresolved | 2 of 4 methods |
| `wrong/drop-trailing-dollar.patch` | drops the trailing `$` instead of keeping it | 3 of 4 methods |
| `wrong/closing-brace-depth-zero.patch` | handles `$}` only at brace depth 0; `${x:{$}}` stays unresolved | 1 method |

`wrong/lookahead-all.patch` moved to `alternatives/`: it pushes every character after a
lone `$` back into normal scanning. It fixes both reported symptoms and every CORE
assertion; it only differs on the CHOICE point (`${a}$${b}` -> `A$B`), which is the
more consistent reading of "a `$` not followed by `{` is ordinary".

## Alternatives (graded correct)

- `alternatives/lookahead-all.patch`: one-character lookahead field for every
  non-`{` character after `$`; resolves placeholders after `$$`.
- `alternatives/pushback-stream.patch`: wraps the source in a `PushbackInputStream`
  and unreads the character after a lone `$` (EOF simply returns the `$`); keeps
  emitting `$$` as a pair, so today's `$$` outputs stay. Different mechanism and no
  new fields, showing the tests do not depend on the PR's structure.

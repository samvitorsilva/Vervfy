# Frontend failures inherited from Phase 1

Read-only evidence: [PR #33](https://github.com/samvitorsilva/Vervfy/pull/33),
head `27d48073269d09d346eee7e5e5a67856bb224594`, latest
[CI run 46184384312](https://github.com/samvitorsilva/Vervfy/actions/runs/46184384312),
frontend job 141100882037. Backend and storage-acl jobs passed. Frontend lint,
TypeScript and production build passed; browser execution reported **14 failed,
130 passed, 1 flaky and 2 skipped**. This evidence predates Phase 2.

| Test location | Existing failing behavior |
| --- | --- |
| button-motion:3 | Pressed scale mismatch |
| interaction-polish:90, :113 | Sheet/command menu behavior |
| interaction-polish:167 | Modal focus containment |
| interaction-polish:221 | Listening recap content |
| palette:9 at 390px and 1440px | Palette/accessibility checks |
| palette:45 at 1440px | Authenticated palette check |
| smoke:62 | Public metadata/manifest expectations |
| smoke:1299 | Mobile lyric/player dimensions |
| smoke:1442 | Listening recap content |
| smoke:1653 | Expired-session browser redirect goes to / instead of /login |
| smoke:1790 | Glass color mismatch |
| smoke:2430 | Playback flow reaches progress-motion assertion: opacity/0.12s vs left/0.25s |

The latest run reports seo:50 (language switching) as flaky. The earlier run
46177840958 listed seo:50 as failed and transient-media recovery as flaky instead.
The two runs must not be conflated.

The expired-session browser failure is not cosmetic and remains an unresolved
frontend behavior; passing backend session tests does not prove that browser
redirect is fixed. Modal focus and accessibility failures also remain meaningful.
They are documented, not waived or relabeled as harmless. No tests, assertions,
timeouts, skips, snapshots, application UI or frontend CI settings were changed by
Phase 2. Its backend storage implementation is not invoked by the unchanged Node
mock backend used by these tests. No fresh main browser reproduction is claimed.

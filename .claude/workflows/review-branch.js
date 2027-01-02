export const meta = {
  name: 'review-branch',
  description: 'Review a branch for standards, spec and correctness, then try to refute each finding',
  whenToUse: 'Before opening or merging a pull request, or when asked to review a branch',
  phases: [
    { title: 'Review', detail: 'one reviewer for standards, one for spec, one or more for correctness; with textOnly, one for the text, and one for spec in a first review; when code changed after all, the rest of the full review follows' },
    { title: 'Verify', detail: 'once all reviewers have ended: one skeptic for each reviewer that found something, shared by those that name the same file' },
  ],
}

// scripts/tests/test_review_branch.mjs runs this with stubs in place of the agents.
//
// The skeptics start once all reviewers have ended. Reviewers with findings in the same file share one.
// The result has one entry per reviewer, with its findings and the verdicts on them. A verdict names the ids of
// the findings that it settles, also those of another reviewer. 'not checked' says that the skeptic left a
// finding out.
//
// Arguments:
//   worktree     full path of a worktree on the branch under review (required)
//   base         what the branch is compared with; default origin/main
//   issues       numbers of the GitHub issues the branch implements, e.g. [346, 333]
//   spec         what was asked for, or the path of a file that says so, when no issue holds it
//                (give issues, spec or both)
//   correctness  one entry per correctness reviewer: the part of the diff it covers, the files to
//                read and the hard cases to try; default one reviewer for the whole diff
//   textOnly     true when the commits change only comments, docstrings or documents. A follow-up review,
//                with base set to the last reviewed commit, then has one reviewer in place of the three
//                axes. A first review, with the default base, has that one and the spec reviewer. When the
//                text reviewer finds that code changed after all, the full review follows in the same run
//   notes        choices made on purpose, and checks that already passed. When the branch changes a page or an
//                import command: what the verify skill's run showed, or why there was none. The spec reviewer
//                reports it when this is missing
const input = typeof args === 'string' ? JSON.parse(args) : args || {}
const { worktree, base = 'origin/main', issues = [], spec = '', correctness = [], textOnly = false, notes = '' } = input
if (!worktree) throw new Error('review-branch needs args.worktree, the full path of the worktree')
if (!issues.length && !spec) throw new Error('review-branch needs args.issues or args.spec')

const SPEC = [
  issues.length &&
    `GitHub issues ${issues.join(', ')}. Read each in full from ${worktree} with
gh issue view <n> --json title,body,comments
An agent brief in the comments replaces the issue body's suggestion, and a later correction replaces what
it corrects.`,
  spec,
]
  .filter(Boolean)
  .join('\n')

const COMMON = `
You review one branch of a Django project, in this worktree: ${worktree}
Diff: git -C ${worktree} diff ${base}...HEAD      Commits: git -C ${worktree} log ${base}..HEAD
What the branch is for:
${SPEC}
${notes && `Notes from the author, which are claims to check and not facts:\n${notes}`}

Rules:
- Change nothing in ${worktree} or in any other checkout, and nothing on GitHub. The taxprotest-*
  containers are production: leave them alone, and run no plain docker compose command. To see what Compose
  reads, you may run docker compose -p <own name> --env-file <file> -f <file> config on made-up files in your
  own directory: it starts nothing.
- To run or change code, first make a copy of your own. Other agents share your scratchpad, so make a new
  directory for all your files, and delete that directory and nothing else when you are done:
  copy=$(mktemp -d <scratchpad>/review-XXXXXX) && git -C ${worktree} archive HEAD | tar -x -C $copy
  Then use the copy's own wrapper: cd $copy && timeout 250 scripts/dc pytest <path> -q
  For all the tests of a county or of counties/common, add -n 4 --dist loadfile: one at a time they can
  outlast that limit.
  Host Python cannot run this project. Runs are safe in parallel. CI runs the whole suite, ruff, black and
  mypy, so run focused tests only. A test in scripts/tests runs on Linux with
  scripts/dc shell-tests <its file name>, from your copy too.
- ${worktree}/scripts/mutants.py breaks the code one way at a time and says which breakages the tests catch.
  Run it from there, not from your copy: it works on copies of its own. Its docstring has the format.
- Reproduce behaviour through the URL, command or task that the user runs. A helper called on its own lacks
  the transaction, the lock and the checks around it, so what it does there counts only when you name the
  caller that reaches that state. For something that another session changes meanwhile, use a
  TransactionTestCase and a second database connection: a TestCase holds a transaction open, so a page gets
  no snapshot in it. This holds for all that you report: findings, existing_bugs, and a skeptic's evidence
  and fix. In existing_bugs, say which ones you only read.
- Report only what the change adds or makes worse. Put a bug that was there before in existing_bugs.
- An empty list is a good answer. Leave out style opinions and restatements of the code.
`

const FINDINGS = {
  type: 'object',
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          title: { type: 'string' },
          file: { type: 'string', description: 'its path from the root of the worktree' },
          location: { type: 'string', description: 'symbol, test name or heading' },
          severity: { type: 'string', enum: ['blocking', 'should-fix', 'judgement'] },
          basis: { type: 'string', description: 'the quoted standard or spec line, or the reproduced failure' },
          detail: { type: 'string', description: 'what is wrong, with the concrete state and result' },
          suggested_fix: { type: 'string' },
        },
        required: ['title', 'file', 'location', 'severity', 'basis', 'detail', 'suggested_fix'],
      },
    },
    existing_bugs: { type: 'array', items: { type: 'string' } },
    checked: { type: 'string', description: 'what you checked and found right, in a few sentences' },
  },
  required: ['findings', 'existing_bugs', 'checked'],
}

const TEXT_FINDINGS = {
  ...FINDINGS,
  properties: {
    ...FINDINGS.properties,
    codeChanged: { type: 'boolean', description: 'whether any code, test or configuration changed' },
  },
  required: [...FINDINGS.required, 'codeChanged'],
}

const VERDICTS = {
  type: 'object',
  properties: {
    verdicts: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          ids: { type: 'array', items: { type: 'string' }, description: 'the ids of the findings that this settles' },
          title: { type: 'string' },
          verdict: { type: 'string', enum: ['confirmed', 'refuted', 'judgement-call'] },
          evidence: { type: 'string', description: 'what you ran or read that settles it' },
          best_fix: { type: 'string' },
        },
        required: ['ids', 'title', 'verdict', 'evidence', 'best_fix'],
      },
    },
  },
  required: ['verdicts'],
}

const STANDARDS_BRIEF = `
Your axis is STANDARDS only. Sources in the worktree: CODING_STANDARDS.md (the main one), AGENTS.md, CONTEXT.md
(domain terms, and the terms on its _Avoid_ lines), and the records in docs/adr/ that cover the changed code.
Report:
(a) each place the diff breaks a documented standard, citing the file and the rule. Apply every rule in
    CODING_STANDARDS.md that the diff touches, by doing what it says: follow the advice of each new message in
    each state that prints it, and break each new protection with scripts/mutants.py.
(b) smells (Fowler), naming the smell and quoting the hunk: Mysterious Name; Duplicated Code; Feature Envy;
    Data Clumps; Primitive Obsession; Repeated Switches; Shotgun Surgery; Divergent Change; Speculative
    Generality (parameters or hooks the spec does not need); Message Chains; Middle Man; Refused Bequest.
    A smell is always a judgement call, and a documented standard overrides it.
(c) each changed or neighbouring sentence in docs, comments and docstrings that is now false or unclear.
Leave out what the linters enforce.`

const SPEC_BRIEF = `
Your axis is SPEC only. Go through every requirement, constraint, acceptance criterion, named test, named
document and "out of scope" line of what the branch is for, and check each against the diff. For every
acceptance criterion, open the test that would fail without it and see that it asserts the criterion through
the interface the spec names.
When the diff changes a page or an import command, docs/agents/building-an-issue.md asks for a run of the
\`verify\` skill. Report it as should-fix when the author's notes do not say what that run showed for this
change, or why there was none. A test run is no such run.
Report (a) what is missing or partial, (b) behaviour nobody asked for, (c) what looks implemented but is
wrong. Quote the spec line for each.`

const correctnessBrief = focus => `
Your axis is CORRECTNESS only: bugs this change introduces. Reproduce each one in your copy, with a test or a
script, before you report it.
${focus || 'Cover the whole diff. Read every caller of what changed, and list the hard cases before you try them.'}
Also run each changed or new test file twice in your copy: as it is, and with --clock-ahead 180, which shows a
test that will start failing on some date.`

const TEXT_BRIEF = `
The commits under review should change only comments, docstrings and documents. First confirm that: for each
changed Python file, compare ast.dump of the parsed code at the merge base (git -C ${worktree} merge-base ${base}
HEAD) and at HEAD, with docstrings removed. If any code, test or configuration changed, set codeChanged to
true, name what changed in checked, report no findings, and stop: a full review then follows.
Otherwise set codeChanged to false, and check each changed sentence, and each neighbouring one that it now
affects, against the code: list the states that it covers, for imports every OperationStatus and CandidateState in counties/common/import_states.py
and a recovery before and after it is applied, and report a state in which the sentence is untrue, or its
advice fails when you follow it. Report all such states at once, so that one fix can cover them. A sentence
that leaves a case out is a finding only when that makes it untrue or misleads the reader into harm.
Check the changed text also against the rules in CODING_STANDARDS.md that apply to text, including the terms on
the _Avoid_ lines of CONTEXT.md.`

const focuses = correctness.length ? correctness : ['']
const firstReview = base === 'origin/main'
const specReviewer = { key: 'spec', brief: SPEC_BRIEF }
const textReviewer = { key: 'text', brief: TEXT_BRIEF, schema: TEXT_FINDINGS }
const FULL_REVIEW = [
  { key: 'standards', brief: STANDARDS_BRIEF },
  specReviewer,
  ...focuses.map((focus, index) => ({
    key: focuses.length > 1 ? `correctness-${index + 1}` : 'correctness',
    brief: correctnessBrief(focus),
  })),
]
const TEXT_REVIEW = firstReview ? [textReviewer, specReviewer] : [textReviewer]

const reviewWith = reviewers => pipeline(reviewers, async ({ key, brief, schema = FINDINGS }) => {
  const review = await agent(COMMON + brief, { label: `review:${key}`, phase: 'Review', schema })
    .catch(error => ({ failed: error.message }))
  if (!review || review.failed) {
    return { axis: key, error: `not reviewed: ${review ? review.failed : 'the reviewer returned nothing'}` }
  }
  const findings = review.findings.map((finding, index) => ({ ...finding, id: `${key}-${index + 1}` }))
  return { axis: key, ...review, findings, verdicts: [] }
})

// The files that a review names. Some reviewers write a path in the worktree or in their own copy, a line
// number behind it, or several files in one field.
const filesIn = ({ findings }) =>
  findings
    .flatMap(({ file }) => (file || '').split(','))
    .map(path => path.trim().replaceAll('\\', '/').replace(/^(\.\/)+/, '').replace(/:\d+(-\d+)?$/, '').toLowerCase())
    .filter(Boolean)
// Two files also count as one when the whole path of one is the end of the other's, such as README.md and
// docs/README.md. Then two reviewers share a skeptic without need.
const isSameFile = (one, other) => one === other || one.endsWith(`/${other}`) || other.endsWith(`/${one}`)
const shareAFile = (one, other) => filesIn(one).some(file => filesIn(other).some(path => isSameFile(file, path)))

// Divide the reviews into sets, one for each skeptic: those that share a file, also through a third one.
function setsForSkeptics(reviews) {
  let sets = []
  for (const review of reviews) {
    const joined = sets.filter(set => set.some(other => shareAFile(other, review)))
    sets = [...sets.filter(set => !joined.includes(set)), [...joined.flat(), review]]
  }
  return sets.map(set => reviews.filter(review => set.includes(review)))
}

async function verify(reviews) {
  const findings = reviews.flatMap(review => review.findings)
  const checked = await agent(
    `${COMMON}
Other reviewers reported the findings below. Each id starts with the axis of its reviewer. Try to refute each
one. Read the code and the quoted standard or spec line yourself, and settle anything about behaviour by
running it in a copy of your own.
Several findings can describe one fault: check that fault once, and give one verdict with the ids of all of
them, and the title of one. Every id belongs in a verdict.
"refuted" means the claim is false or the change did not cause it. "judgement-call" means it is true but
reasonable people could leave it. Give the smallest right fix for each confirmed one. Test a fix before you
give it: run a code fix, and check a new sentence against every state that it covers, as you checked the old
one. Say in best_fix what you tested.
${JSON.stringify(findings, null, 1)}`,
    { label: `verify:${reviews.map(review => review.axis).join('+')}`, phase: 'Verify', schema: VERDICTS },
  ).catch(() => null)
  if (!checked) return reviews.map(({ axis }) => [axis, 'none: the skeptic failed'])

  for (const { ids, title } of checked.verdicts) {
    if (!ids.length || ids.some(id => !findings.some(finding => finding.id === id))) {
      log(`A skeptic gave a verdict that names no finding or an unknown one: ${title}`)
    }
  }
  return reviews.map(review => {
    const own = review.findings.map(({ id }) => id)
    const given = checked.verdicts.filter(({ ids }) => ids.some(id => own.includes(id)))
    const left = review.findings.filter(({ id }) => !given.some(({ ids }) => ids.includes(id)))
    const missing = left.map(({ id, title }) => ({
      ids: [id], title, verdict: 'not checked', evidence: 'the skeptic gave no verdict on it', best_fix: '',
    }))
    return [review.axis, [...given, ...missing]]
  })
}

let entries = await reviewWith(textOnly ? TEXT_REVIEW : FULL_REVIEW)
if (entries.some(entry => entry && entry.codeChanged)) {
  log('Code changed after all, so the full review was started.')
  entries = [...entries, ...(await reviewWith(FULL_REVIEW.filter(reviewer => !TEXT_REVIEW.includes(reviewer))))]
}
// Only now, because a reviewer that is still at work could find the same fault.
const toCheck = entries.filter(entry => entry && !entry.error && !entry.codeChanged && entry.findings.length)
const verdicts = new Map((await pipeline(setsForSkeptics(toCheck), verify)).flat())
return entries.map(entry => (entry && verdicts.has(entry.axis) ? { ...entry, verdicts: verdicts.get(entry.axis) } : entry))

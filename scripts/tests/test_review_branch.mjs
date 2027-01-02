// Behavior checks for .claude/workflows/review-branch.js. Runs the workflow with stubs in place of its
// agents, so it shows which agents start and what they are told, not whether they do it.
//
//   node scripts/tests/test_review_branch.mjs
import { readFileSync } from 'node:fs'

const WORKFLOW = new URL('../../.claude/workflows/review-branch.js', import.meta.url)
const FINDING = { title: 'a finding' }
const review = (...files) => ({ findings: files.map(file => ({ ...FINDING, file })), existing_bugs: [], checked: '' })
const CLEAN = review()
const CHANGED = { ...CLEAN, codeChanged: true }
const COMPOSE =
  /run no plain docker compose command\.[^-]*docker compose -p <own name> --env-file <file> -f <file> config/
// A phrase that only the brief of that axis holds.
const BRIEFS = {
  standards: 'Your axis is STANDARDS',
  spec: 'Your axis is SPEC',
  correctness: 'Your axis is CORRECTNESS',
  text: 'set codeChanged to',
}
const verdict = (...ids) => ({ ids, title: FINDING.title, verdict: 'confirmed', evidence: '', best_fix: '' })
// The ids of the findings that a skeptic is told.
const idsIn = prompt => [...prompt.matchAll(/"id": "([^"]+)"/g)].map(match => match[1])

function check(condition, message) {
  if (!condition) throw new Error(message)
}
function same(actual, expected, message) {
  const [got, wanted] = [actual, expected].map(value => JSON.stringify(value))
  check(got === wanted, `${message}: expected ${wanted}, got ${got}`)
}

// As the real one: a stage that throws leaves null in place of its item.
const pipeline = (items, ...stages) =>
  Promise.all(
    items.map(async (item, index) => {
      let result = item
      try {
        for (const stage of stages) result = await stage(result, item, index)
      } catch {
        return null
      }
      return result
    }),
  )

// The agents for each axis: its reviewer, and the skeptic for what that found.
const withSkeptics = (...axes) => axes.flatMap(axis => [`review:${axis}`, `verify:${axis}`])

async function main() {
  const source = readFileSync(WORKFLOW, 'utf8')
  // The workflow is no module: it has a top-level return, and its globals are given to it.
  const AsyncFunction = (async () => {}).constructor
  const workflow = new AsyncFunction('args', 'agent', 'pipeline', 'log', source.replace('export const meta', 'const meta'))

  // Run it with a stub that answers for each agent by its label; undefined stands for the usual answer.
  async function run(args, answer = () => undefined) {
    const started = []
    const prompts = {}
    const schemas = {}
    const logged = []
    const agent = async (prompt, { label, schema }) => {
      started.push(label)
      prompts[label] = prompt
      schemas[label] = schema
      const given = await answer(label, prompt)
      if (given !== undefined) return given
      const [kind, axis] = label.split(':')
      // Each reviewer finds something in a file of its own, so that each has a skeptic of its own.
      return kind === 'review' ? review(`${axis}.md`) : { verdicts: idsIn(prompt).map(id => verdict(id)) }
    }
    const entries = await workflow({ worktree: '/w', issues: [1], ...args }, agent, pipeline, line => logged.push(line))
    check(entries.every(Boolean), 'an axis is missing from the result')
    return { started, prompts, schemas, logged, entries, entry: axis => entries.find(entry => entry.axis === axis) }
  }
  const agents = ({ started }) => started.toSorted()

  // The expected rules come from the workflow, so that an edited rule needs no edit here.
  const found = source.match(/\nRules:\n([^`]+)`/)
  check(found, 'the rules in COMMON were not found')
  const rules = found[1].replaceAll('${worktree}', '/w')
  check(!rules.includes('${'), 'the rules hold a value that this test does not fill in')
  function checkRules(name, { prompts }) {
    for (const [label, prompt] of Object.entries(prompts)) {
      check(prompt.includes(rules), `${name}: the prompt of ${label} lacks the rules in COMMON`)
      // In fixed text, because the rules are compared with their own source.
      check(COMPOSE.test(prompt), `${name}: the prompt of ${label} lacks the ban on docker compose with its exception`)
    }
  }

  const two = { correctness: ['the first part', 'the second part'] }
  for (const [name, args, axes] of [
    ['first review', {}, ['standards', 'spec', 'correctness']],
    ['follow-up', { base: 'abc' }, ['standards', 'spec', 'correctness']],
    ['first text review', { textOnly: true }, ['text', 'spec']],
    ['text follow-up', { textOnly: true, base: 'abc' }, ['text']],
    ['two correctness reviewers', two, ['standards', 'spec', 'correctness-1', 'correctness-2']],
  ]) {
    const result = await run(args)
    same(agents(result), withSkeptics(...axes).sort(), `${name}: agents`)
    same(result.entries.map(entry => entry.axis), axes, `${name}: axes`)
    checkRules(name, result)
    for (const axis of axes) {
      const [review, verify] = [`review:${axis}`, `verify:${axis}`]
      check(result.prompts[review].includes(BRIEFS[axis.split('-')[0]]), `${name}: ${review} lacks the brief of its axis`)
      const base = args.base || 'origin/main'
      for (const command of [`diff ${base}...HEAD`, `log ${base}..HEAD`]) {
        check(result.prompts[review].includes(command), `${name}: ${review} is not told to run ${command}`)
      }
      check(result.prompts[verify].includes(FINDING.title), `${name}: ${verify} is not told the finding`)
      check('verdicts' in result.schemas[verify].properties, `${name}: ${verify} is not asked for verdicts`)
      same(result.entry(axis).verdicts, [verdict(`${axis}-1`)], `${name}: the verdicts for ${axis}`)
    }
  }

  const unverified = await run({})
  check(/`verify` skill\. Report it/.test(unverified.prompts['review:spec']), 'the spec reviewer does not ask for the verify run')

  const { prompts } = await run(two)
  for (const [axis, own, other] of [['correctness-1', ...two.correctness], ['correctness-2', ...two.correctness.toReversed()]]) {
    check(prompts[`review:${axis}`].includes(own), `${axis} is not told its part`)
    check(!prompts[`review:${axis}`].includes(other), `${axis} is told the other one's part`)
  }

  const clean = await run({}, label => (label === 'review:spec' ? CLEAN : undefined))
  check(!('verify:spec' in clean.prompts), 'a skeptic started without findings')
  same(clean.entry('spec').verdicts, [], 'the verdicts without findings')

  // Only the text reviewer can say that code changed, and it has to say whether it did.
  const text = await run({ textOnly: true })
  check(text.schemas['review:text'].required.includes('codeChanged'), 'the text reviewer need not say whether code changed')
  same(text.schemas['review:text'].properties.codeChanged.type, 'boolean', 'the type of codeChanged')
  for (const value of ['true', 'false']) {
    const told = new RegExp(`set codeChanged to\\s+${value}`).test(text.prompts['review:text'])
    check(told, `the text reviewer is not told when to set codeChanged to ${value}`)
  }
  check(!('codeChanged' in text.schemas['review:spec'].properties), 'the spec reviewer is asked whether code changed')

  // A text review of commits that change code after all goes on as a full review.
  for (const base of [{}, { base: 'abc' }]) {
    const first = !base.base
    const name = first ? 'a first text review' : 'a text follow-up'
    for (const [kind, answer] of [['no finding', CHANGED], ['a finding', { ...CHANGED, ...review('standards.md'), codeChanged: true }]]) {
      for (const [correctness, axes] of [[[], ['correctness']], [two.correctness, ['correctness-1', 'correctness-2']]]) {
        const what = `${name} of changed code with ${kind}`
        const result = await run({ textOnly: true, ...base, correctness }, label => (label === 'review:text' ? answer : undefined))
        same(agents(result), withSkeptics('standards', 'spec', ...axes).concat('review:text').sort(), `${what}: agents`)
        same(result.entries.map(entry => entry.axis).sort(), ['standards', 'spec', 'text', ...axes].sort(), `${what}: axes`)
        same(result.entry('text').verdicts, [], `${what}: the verdicts for text`)
        same(result.logged.length, 1, `${what}: log lines`)
        check(/full review/.test(result.logged[0]), `${what}: the log does not name the full review`)
        checkRules(what, result)
        if (correctness.length) check(result.prompts['review:correctness-2'].includes(two.correctness[1]), `${what}: a part is lost`)
      }
    }
    const spec = first ? withSkeptics('spec') : []
    for (const [kind, answer, started] of [
      ['an ordinary finding', { ...review('text.md'), codeChanged: false }, withSkeptics('text')],
      ['no finding', { ...CLEAN, codeChanged: false }, ['review:text']],
      ['no answer', null, ['review:text']],
    ]) {
      const result = await run({ textOnly: true, ...base }, label => (label === 'review:text' ? answer : undefined))
      same(agents(result), [...started, ...spec].sort(), `${name} with ${kind}: agents`)
      same(result.logged, [], `${name} with ${kind}: log`)
      same(Boolean(result.entry('text').error), answer === null, `${name} with ${kind}: error`)
    }
  }

  // Runs a review in which each axis of `files` finds something in those files, and the others find nothing.
  const findingIn = (files, args = {}, answer = () => undefined) =>
    run(args, (label, prompt) => {
      const [kind, axis] = label.split(':')
      return kind === 'review' ? review(...(files[axis] || [])) : answer(label, prompt)
    })
  const skeptics = result => agents(result).filter(label => label.startsWith('verify:'))

  for (const [one, other] of [
    ['/tmp/review-1/docs/a.md', './docs/a.md'],
    ['docs/a.md', 'E:\\x\\docs\\a.md'],
    ['/tmp/review-1/docs/a.md', 'Docs/a.md:12'],
    ['docs/a.md:3-9', 'scripts/b, docs/a.md'],
  ]) {
    const name = `findings in ${one} and ${other}`
    const shared = await findingIn({ standards: [one], spec: ['c.md', other], correctness: ['d.md'] })
    same(skeptics(shared), ['verify:correctness', 'verify:standards+spec'], `${name}: skeptics`)
    same(idsIn(shared.prompts['verify:standards+spec']), ['standards-1', 'spec-1', 'spec-2'], `${name}: findings told`)
    checkRules(name, shared)
  }
  for (const [one, other] of [['docs/a.md', 'docs/b.md'], ['docs/a.md', 'docs/aa.md'], ['a.md', 'docs/ba.md'], ['docs/ba.md', 'a.md'], ['', ''], [' , ', undefined]]) {
    const apart = await findingIn({ standards: [one], spec: [other] })
    same(skeptics(apart), ['verify:spec', 'verify:standards'], `findings in '${one}' and '${other}': skeptics`)
  }
  // The first two share no file, and the third shares one with each.
  const chain = { standards: ['a.md'], spec: ['b.md'], 'correctness-1': ['d.md'], 'correctness-2': ['a.md', 'b.md'] }
  const chained = await findingIn(chain, two)
  same(skeptics(chained), ['verify:correctness-1', 'verify:standards+spec+correctness-2'], 'a chain of files: skeptics')

  const late = { standards: ['a.md'], spec: ['b.md'], 'correctness-1': ['a.md'], 'correctness-2': ['a.md', 'b.md'] }
  same(skeptics(await findingIn(late, two)), ['verify:standards+spec+correctness-1+correctness-2'], 'a late link: skeptics')

  // What one skeptic says about the findings of two axes.
  const both = { standards: ['a.md'], spec: ['a.md', 'a.md'], correctness: ['d.md'] }
  const answering = verdicts => findingIn(both, {}, label => (label.includes('+') ? { verdicts } : undefined))
  const once = await answering([verdict('standards-1', 'spec-2'), verdict('spec-1')])
  same(once.entries.map(entry => entry.axis), ['standards', 'spec', 'correctness'], 'a shared skeptic: axes')
  same(once.entry('spec').findings.map(finding => finding.id), ['spec-1', 'spec-2'], 'the ids in the result')
  same(once.entry('standards').verdicts, [verdict('standards-1', 'spec-2')], 'a shared verdict: standards')
  same(once.entry('spec').verdicts, [verdict('standards-1', 'spec-2'), verdict('spec-1')], 'a shared verdict: spec')
  same(once.entry('correctness').verdicts, [verdict('correctness-1')], 'a shared verdict: correctness')
  same(once.logged, [], 'verdicts on known findings: log')

  const silent = await answering([verdict('spec-1'), verdict('spec-9'), verdict(), verdict('spec-1', 'spec-9')])
  same(silent.entry('standards').verdicts.map(({ ids, verdict }) => [ids, verdict]), [[['standards-1'], 'not checked']], 'no verdict')
  same(silent.entry('spec').verdicts.map(({ ids, verdict }) => [ids, verdict]), [[['spec-1'], 'confirmed'], [['spec-1', 'spec-9'], 'confirmed'], [['spec-2'], 'not checked']], 'a missing verdict')
  same(silent.logged.length, 3, 'verdicts on unknown findings: log lines')
  check(silent.logged.every(line => line.includes(FINDING.title)), 'the log does not name a verdict on an unknown finding')

  // No skeptic starts before the last reviewer has ended.
  const ended = new Set()
  for (const [name, args] of [['a full review', {}], ['a text review of changed code', { textOnly: true }]]) {
    let reviewing = 0
    let early = ''
    await run(args, async label => {
      if (label.startsWith('verify:')) {
        if (reviewing || !ended.has('correctness')) early = label
        return undefined
      }
      reviewing += 1
      await new Promise(resolve => setTimeout(resolve, label === 'review:correctness' ? 20 : 0))
      reviewing -= 1
      ended.add(label.split(':')[1])
      return label === 'review:text' ? CHANGED : undefined
    })
    check(!early, `${name}: ${early} started before the reviewers had ended`)
    ended.clear()
  }

  const boom = () => {
    throw new Error('boom')
  }
  for (const [how, fail] of [['returns nothing', () => null], ['throws', boom]]) {
    const failed = await run({}, label => (label === 'review:spec' ? fail() : undefined))
    check(failed.entry('spec').error, `a reviewer that ${how} leaves no error`)
    same(agents(failed), withSkeptics('correctness', 'standards').concat('review:spec').sort(), `a reviewer that ${how}: agents`)
    same(failed.entries.length, 3, `a reviewer that ${how}: entries`)

    const verify = await run({}, label => (label === 'verify:spec' ? fail() : undefined))
    same(verify.entry('spec').findings.map(finding => finding.title), [FINDING.title], `a skeptic that ${how}: findings`)
    check(/skeptic failed/.test(verify.entry('spec').verdicts), `a skeptic that ${how} is not reported`)
    const shared = await findingIn(both, {}, label => (label.includes('+') ? fail() : undefined))
    for (const axis of ['standards', 'spec']) {
      same(shared.entry(axis).findings.length, both[axis].length, `a shared skeptic that ${how}: findings of ${axis}`)
      check(/skeptic failed/.test(shared.entry(axis).verdicts), `a shared skeptic that ${how} is not reported for ${axis}`)
    }
    same(shared.entry('correctness').verdicts, [verdict('correctness-1')], `a shared skeptic that ${how}: the other one`)
  }

  for (const args of [{ worktree: '' }, { issues: [] }]) {
    let started = false
    let refused = false
    await run(args, () => void (started = true)).catch(() => (refused = true))
    check(refused && !started, `${JSON.stringify(args)} was accepted`)
  }
}

try {
  await main()
} catch (error) {
  console.error(`FAIL: ${error.message}`)
  process.exit(1)
}
console.log('review-branch checks passed')

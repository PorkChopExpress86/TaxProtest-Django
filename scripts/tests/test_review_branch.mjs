// Behavior checks for .claude/workflows/review-branch.js. Runs the workflow with stubs in place of its
// agents, so it shows which agents start and what they are told, not whether they do it.
//
//   node scripts/tests/test_review_branch.mjs
import { readFileSync } from 'node:fs'

const WORKFLOW = new URL('../../.claude/workflows/review-branch.js', import.meta.url)
const REVIEW = { findings: [{ title: 'a finding' }], existing_bugs: [], checked: '' }
const CLEAN = { ...REVIEW, findings: [] }
const VERDICTS = { verdicts: [{ title: 'a finding', verdict: 'confirmed' }] }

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
  const workflow = new AsyncFunction('args', 'agent', 'pipeline', source.replace('export const meta', 'const meta'))

  // Run it with a stub that answers for each agent by its label; undefined stands for the usual answer.
  async function run(args, answer = () => undefined) {
    const prompts = {}
    const agent = async (prompt, { label }) => {
      check(!(label in prompts), `${label} started twice`)
      prompts[label] = prompt
      const given = answer(label)
      return given === undefined ? (label.startsWith('review:') ? REVIEW : VERDICTS) : given
    }
    const entries = await workflow({ worktree: '/w', issues: [1], ...args }, agent, pipeline)
    check(entries.every(Boolean), 'an axis is missing from the result')
    return { prompts, entries, entry: axis => entries.find(entry => entry.axis === axis) }
  }
  const agents = ({ prompts }) => Object.keys(prompts).sort()

  // The expected rules come from the workflow, so that an edited rule needs no edit here.
  const found = source.match(/\nRules:\n([^`]+)`/)
  check(found, 'the rules in COMMON were not found')
  const rules = found[1].replaceAll('${worktree}', '/w')
  check(!rules.includes('${'), 'the rules hold a value that this test does not fill in')
  function checkRules(name, { prompts }) {
    for (const [label, prompt] of Object.entries(prompts)) {
      check(prompt.includes(rules), `${name}: the prompt of ${label} lacks the rules in COMMON`)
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
  }

  const { prompts } = await run(two)
  for (const [axis, own, other] of [['correctness-1', ...two.correctness], ['correctness-2', ...two.correctness.toReversed()]]) {
    check(prompts[`review:${axis}`].includes(own), `${axis} is not told its part`)
    check(!prompts[`review:${axis}`].includes(other), `${axis} is told the other one's part`)
  }

  const clean = await run({}, label => (label === 'review:spec' ? CLEAN : undefined))
  check(!('verify:spec' in clean.prompts), 'a skeptic started without findings')
  same(clean.entry('spec').verdicts, [], 'the verdicts without findings')

  const boom = () => {
    throw new Error('boom')
  }
  for (const [how, fail] of [['returns nothing', () => null], ['throws', boom]]) {
    const review = await run({}, label => (label === 'review:spec' ? fail() : undefined))
    check(review.entry('spec').error, `a reviewer that ${how} leaves no error`)
    same(agents(review), withSkeptics('correctness', 'standards').concat('review:spec').sort(), `a reviewer that ${how}: agents`)
    same(review.entries.length, 3, `a reviewer that ${how}: entries`)

    const verify = await run({}, label => (label === 'verify:spec' ? fail() : undefined))
    same(verify.entry('spec').findings, REVIEW.findings, `a skeptic that ${how}: findings`)
    check(/skeptic failed/.test(verify.entry('spec').verdicts), `a skeptic that ${how} is not reported`)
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

/*
 * Passthrough prebuild: the self-contained comparison page and the doc images
 * live in ../docs (the repo's committed docs tree). Copying them into public/
 * keeps their published URLs stable.
 *
 * The onboarding one-pager is a Starlight page now (src/content/docs/onboarding.mdx).
 * Release assets and old links still point at /triage-pg/onboarding.html, so that
 * path gets a redirect stub to /triage-pg/onboarding/.
 * public/ copies are generated — gitignored, never edited.
 */
import { cpSync, mkdirSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const docs = join(here, '..', '..', 'docs')
const pub = join(here, '..', 'public')

mkdirSync(pub, { recursive: true })
cpSync(join(docs, 'triage-pg-vs-dssg-triage.html'), join(pub, 'triage-pg-vs-dssg-triage.html'))
cpSync(join(docs, 'images'), join(pub, 'images'), { recursive: true })
const onboarding = '/triage-pg/onboarding/'
writeFileSync(
  join(pub, 'onboarding.html'),
  `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>triage-pg — onboarding one-pager</title>
<link rel="canonical" href="https://ccd-ia.github.io${onboarding}">
<meta http-equiv="refresh" content="0; url=${onboarding}">
</head>
<body><p>The onboarding one-pager moved to <a href="${onboarding}">${onboarding}</a>.</p></body>
</html>
`,
)
console.log('passthrough: triage-pg-vs-dssg-triage.html, images/; redirect: onboarding.html')

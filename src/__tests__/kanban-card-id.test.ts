import { describe, it, expect, afterEach } from 'vitest'
import Database from 'better-sqlite3'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Readable } from 'node:stream'
import { initDatabase, getDb } from '../db.js'
import { tryHandleKanban } from '../web/routes/kanban.js'
import type { RouteContext } from '../web/routes/types.js'

// A kanban card whose id is NULL is invisible to every /api/kanban/<id> route:
// it cannot be moved, commented on, dispatched or audited. SQLite allowed it
// because a bare `id TEXT PRIMARY KEY` still accepts NULL, and agents insert
// cards straight through the sqlite3 CLI without naming the id column. These
// tests lock both halves of the fix: the schema can no longer store a NULL id,
// and the create route can no longer be talked into writing one.

const tmpDirs: string[] = []

function tempDbPath(): string {
  const dir = mkdtempSync(join(tmpdir(), 'kanban-id-'))
  tmpDirs.push(dir)
  return join(dir, 'test.db')
}

afterEach(() => {
  let dir: string | undefined
  while ((dir = tmpDirs.pop())) rmSync(dir, { recursive: true, force: true })
})

// The schema as it shipped before the fix: no 'testing' status, nullable id,
// no dispatched_at. Seeded through a raw handle so initDatabase() meets a
// genuine legacy file rather than one we already migrated.
function seedLegacyDb(path: string, opts: { withTestingStatus: boolean }): void {
  const statuses = opts.withTestingStatus
    ? "'planned','in_progress','testing','waiting','done'"
    : "'planned','in_progress','waiting','done'"
  const raw = new Database(path)
  raw.exec(`
    CREATE TABLE kanban_cards (
      id TEXT PRIMARY KEY,
      title TEXT NOT NULL,
      description TEXT,
      status TEXT NOT NULL DEFAULT 'planned' CHECK(status IN (${statuses})),
      assignee TEXT,
      priority TEXT NOT NULL DEFAULT 'normal' CHECK(priority IN ('low','normal','high','urgent')),
      project TEXT,
      due_date INTEGER,
      sort_order REAL NOT NULL DEFAULT 0,
      created_at INTEGER NOT NULL,
      updated_at INTEGER NOT NULL,
      archived_at INTEGER,
      parent_id TEXT REFERENCES kanban_cards(id)
      ${opts.withTestingStatus ? ', dispatched_at INTEGER' : ''}
    )
  `)
  const now = 1784000000
  const ins = raw.prepare(
    'INSERT INTO kanban_cards (id, title, status, assignee, parent_id, sort_order, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)'
  )
  ins.run('card-parent', 'Parent card', 'planned', 'picard', null, 0, now, now)
  ins.run('card-child', 'Child card', 'planned', 'geordi', 'card-parent', 1, now, now)
  // The damaged rows: exactly how an agent's direct INSERT lands them.
  raw.prepare(
    "INSERT INTO kanban_cards (title, description, status, priority, created_at, updated_at) VALUES (?, ?, 'in_progress', 'high', ?, ?)"
  ).run('NULL id card A', 'created by a direct sqlite3 INSERT', now, now)
  raw.prepare(
    "INSERT INTO kanban_cards (title, description, status, priority, created_at, updated_at) VALUES (?, ?, 'waiting', 'normal', ?, ?)"
  ).run('NULL id card B', 'created by a direct sqlite3 INSERT', now, now)
  expect(raw.prepare('SELECT COUNT(*) AS n FROM kanban_cards WHERE id IS NULL').get()).toEqual({ n: 2 })
  raw.close()
}

describe('kanban_cards id migration', () => {
  it('backfills NULL ids and enforces NOT NULL on a legacy schema', () => {
    const path = tempDbPath()
    seedLegacyDb(path, { withTestingStatus: false })

    initDatabase(path)
    const db = getDb()

    expect(db.prepare('SELECT COUNT(*) AS n FROM kanban_cards WHERE id IS NULL').get()).toEqual({ n: 0 })
    // No row lost, no id collision introduced by the backfill.
    const counts = db.prepare('SELECT COUNT(*) AS total, COUNT(DISTINCT id) AS distinct_ids FROM kanban_cards').get() as {
      total: number
      distinct_ids: number
    }
    expect(counts).toEqual({ total: 4, distinct_ids: 4 })

    // The repaired cards keep their content and are now addressable by id.
    const repaired = db.prepare("SELECT id, title, status FROM kanban_cards WHERE title LIKE 'NULL id card%' ORDER BY title").all() as {
      id: string
      title: string
      status: string
    }[]
    expect(repaired.map((r) => r.title)).toEqual(['NULL id card A', 'NULL id card B'])
    expect(repaired[0].status).toBe('in_progress')
    for (const row of repaired) expect(row.id).toMatch(/^[0-9a-f]{8}$/)

    // Untouched cards keep their original ids, including the parent link.
    expect(db.prepare("SELECT parent_id FROM kanban_cards WHERE id = 'card-child'").get()).toEqual({ parent_id: 'card-parent' })
  })

  it('rebuilds a schema that already has testing status but still allows a NULL id', () => {
    const path = tempDbPath()
    seedLegacyDb(path, { withTestingStatus: true })

    initDatabase(path)
    const db = getDb()

    const sql = (db.prepare("SELECT sql FROM sqlite_master WHERE type='table' AND name='kanban_cards'").get() as { sql: string }).sql
    expect(sql).toContain('id TEXT PRIMARY KEY NOT NULL')
    // The self-referencing FK must point at the renamed table, not at the
    // scratch name -- sqlite3's legacy_alter_table pragma gets this wrong,
    // better-sqlite3 rewrites it correctly. Guards against running the
    // rebuild from the CLI.
    expect(sql).not.toContain('kanban_cards_new')
    expect(db.pragma('foreign_key_check')).toEqual([])
    expect(db.pragma('integrity_check', { simple: true })).toBe('ok')
    expect(db.prepare('SELECT COUNT(*) AS n FROM kanban_cards WHERE id IS NULL').get()).toEqual({ n: 0 })
  })

  it('is idempotent -- a second init neither rebuilds nor reissues ids', () => {
    const path = tempDbPath()
    seedLegacyDb(path, { withTestingStatus: true })

    initDatabase(path)
    const first = getDb().prepare('SELECT rowid AS rid, id FROM kanban_cards ORDER BY rowid').all()
    const firstSql = (getDb().prepare("SELECT sql FROM sqlite_master WHERE type='table' AND name='kanban_cards'").get() as { sql: string }).sql

    initDatabase(path)
    const second = getDb().prepare('SELECT rowid AS rid, id FROM kanban_cards ORDER BY rowid').all()
    const secondSql = (getDb().prepare("SELECT sql FROM sqlite_master WHERE type='table' AND name='kanban_cards'").get() as { sql: string }).sql

    expect(second).toEqual(first)
    expect(secondSql).toBe(firstSql)
  })
})

describe('kanban_cards id constraints on a fresh schema', () => {
  it('rejects an explicit NULL id and mints one when the column is omitted', () => {
    initDatabase(':memory:')
    const db = getDb()
    const now = 1784000000

    expect(() =>
      db.prepare('INSERT INTO kanban_cards (id, title, status, created_at, updated_at) VALUES (NULL, ?, ?, ?, ?)')
        .run('explicit null', 'planned', now, now)
    ).toThrow(/NOT NULL constraint failed/)

    // The direct-INSERT shape agents actually use -- no id column at all.
    db.prepare(
      "INSERT INTO kanban_cards (title, description, status, priority, created_at, updated_at) VALUES (?, ?, 'planned', 'high', ?, ?)"
    ).run('agent direct insert', 'no id column', now, now)
    const row = db.prepare("SELECT id FROM kanban_cards WHERE title = 'agent direct insert'").get() as { id: string }
    expect(row.id).toMatch(/^[0-9a-f]{8}$/)
  })
})

function fakeCtx(path: string, method: string, body?: unknown): { ctx: RouteContext; out: { status: number; body: any } } {
  const out: { status: number; body: any } = { status: 200, body: null }
  const res: any = {
    writeHead(status: number) { out.status = status; return res },
    end(chunk?: string) { if (chunk) out.body = JSON.parse(chunk) },
  }
  const req: any = body === undefined ? {} : Readable.from([Buffer.from(JSON.stringify(body))])
  const url = new URL(`http://localhost:3420${path}`)
  return { ctx: { req, res, path: url.pathname, method, url } as RouteContext, out }
}

describe('POST /api/kanban id handling', () => {
  it('ignores a null id in the body and stores the generated one', async () => {
    initDatabase(':memory:')
    const { ctx, out } = fakeCtx('/api/kanban', 'POST', { title: 'Body carries a null id', id: null })

    expect(await tryHandleKanban(ctx)).toBe(true)
    expect(out.body.ok).toBe(true)
    expect(out.body.id).toMatch(/^[0-9a-f]{8}$/)

    // The reported id must be the stored id -- the old spread returned a
    // generated id while writing NULL.
    const stored = getDb().prepare("SELECT id FROM kanban_cards WHERE title = 'Body carries a null id'").get() as { id: string }
    expect(stored.id).toBe(out.body.id)
    expect(getDb().prepare('SELECT COUNT(*) AS n FROM kanban_cards WHERE id IS NULL').get()).toEqual({ n: 0 })
  })

  it('keeps a caller-supplied speaking id', async () => {
    initDatabase(':memory:')
    const { ctx, out } = fakeCtx('/api/kanban', 'POST', { title: 'RO factory org', id: 'card-ro-gyar-org' })

    expect(await tryHandleKanban(ctx)).toBe(true)
    expect(out.body.id).toBe('card-ro-gyar-org')
    expect(getDb().prepare("SELECT title FROM kanban_cards WHERE id = 'card-ro-gyar-org'").get()).toEqual({ title: 'RO factory org' })
  })

  it('falls back to a generated id when the body sends a blank one', async () => {
    initDatabase(':memory:')
    const { ctx, out } = fakeCtx('/api/kanban', 'POST', { title: 'Blank id', id: '   ' })

    expect(await tryHandleKanban(ctx)).toBe(true)
    expect(out.body.id).toMatch(/^[0-9a-f]{8}$/)
    const stored = getDb().prepare("SELECT id FROM kanban_cards WHERE title = 'Blank id'").get() as { id: string }
    expect(stored.id).toBe(out.body.id)
  })
})

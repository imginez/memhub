import { DatabaseSync } from 'node:sqlite';

const dbPath = process.argv[2] || process.env.DB;
if (!dbPath) {
  console.error('usage: node mem-size.mjs <MEMORY_DB>');
  console.error('  或  DB=<MEMORY_DB> node mem-size.mjs');
  process.exit(2);
}

const db = new DatabaseSync(dbPath, { readOnly: true });
const colsOf = (t) => {
  try {
    return db.prepare(`pragma table_info(${t})`).all().map((r) => r.name);
  } catch {
    return [];
  }
};

let total = 0;
for (const t of ['user', 'rules']) {
  const cols = colsOf(t);
  if (!cols.length) {
    console.log(`${t}\t(表不存在)`);
    continue;
  }
  const projCol = ['project', 'project_tag', 'project_name'].find((c) => cols.includes(c));
  if (projCol) {
    const rows = db.prepare(
      `select coalesce(${projCol},'(未标记)') p, count(*) c, sum(length(content)) s
         from ${t} where status = ? group by p order by s desc`
    ).all('active');
    for (const r of rows) {
      total += r.s || 0;
      console.log(`${t}\t${r.p}\t${r.c} 条\t${r.s} 字`);
    }
  } else {
    const row = db.prepare(
      `select count(*) c, sum(length(content)) s from ${t} where status = ?`
    ).get('active');
    total += row.s || 0;
    console.log(`${t}\t(无 project 列，全表)\t${row.c} 条\t${row.s} 字`);
  }
}
console.log(`合计\t-\t-\t${total} 字（口径：只算 active，SQLite length(content)）`);

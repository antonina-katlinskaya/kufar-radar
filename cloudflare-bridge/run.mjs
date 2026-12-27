import {scan} from './worker.mjs';

const {
  CF_ACCOUNT_ID,
  BIR_D1_DATABASE_ID,
  CF_D1_API_TOKEN,
  KUFAR_PRIORITY_PROFILES = '',
  KUFAR_GROUP = '',
  BIR_ADS_ARCHIVE_ENABLED = '0',
  BIR_FX_SKIP_ENABLED = '0'
} = process.env;

if (!CF_ACCOUNT_ID || !BIR_D1_DATABASE_ID || !CF_D1_API_TOKEN) {
  throw Error('Missing CF_ACCOUNT_ID, BIR_D1_DATABASE_ID or CF_D1_API_TOKEN');
}

const endpoint = `https://api.cloudflare.com/client/v4/accounts/${encodeURIComponent(CF_ACCOUNT_ID)}/d1/database/${encodeURIComponent(BIR_D1_DATABASE_ID)}/query`;

// Observe existing D1 response metadata; never issue extra queries.
const usage = {rowsRead:0, rowsWritten:0, missingMeta:0, operations:{}};
function recordUsage(statements, results) {
  for (let i=0; i<statements.length; i++) {
    const sql=statements[i].sql;
    const match=sql.match(/^\s*(SELECT|INSERT(?:\s+OR\s+\w+)?|UPDATE|DELETE|CREATE)\b/i);
    const verb=(match?.[1] || 'OTHER').toUpperCase().split(/\s+/)[0];
    const table=sql.match(/\b(?:FROM|INTO|UPDATE|TABLE(?:\s+IF\s+NOT\s+EXISTS)?)\s+([\w]+)/i)?.[1] || 'other';
    const key=verb+' '+table;
    const op=usage.operations[key] ??= {queries:0,rowsRead:0,rowsWritten:0,missingMeta:0};
    op.queries++;
    const meta=results?.[i]?.meta;
    if (!Number.isFinite(meta?.rows_read) || !Number.isFinite(meta?.rows_written)) {
      usage.missingMeta++; op.missingMeta++; continue;
    }
    usage.rowsRead+=meta.rows_read; usage.rowsWritten+=meta.rows_written;
    op.rowsRead+=meta.rows_read; op.rowsWritten+=meta.rows_written;
  }
}

async function query(statements) {
  const payload = statements.length === 1
    ? {sql: statements[0].sql, params: statements[0].params}
    : {batch: statements.map(({sql, params}) => ({sql, params}))};

  const response = await fetch(endpoint, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${CF_D1_API_TOKEN}`,
      'Content-Type': 'application/json'
    },
    body: JSON.stringify(payload)
  });

  if (!response.ok) { recordUsage(statements, []); throw Error(`D1 HTTP ${response.status}`); }
  const body = await response.json();
  recordUsage(statements, body.result);
  if (!body.success || !Array.isArray(body.result) || body.result.length !== statements.length ||
      body.result.some(result => result.success === false)) {
    throw Error(`D1 query failed: ${JSON.stringify(body.errors ?? body.result?.map(r => r.error ?? null))}`);
  }
  return body.result;
}

function prepared(sql, params = []) {
  const statement = {sql, params};
  return {
    statement,
    async all() { return (await query([statement]))[0]; },
    async run() { return (await query([statement]))[0]; },
    async first() {
      const result = (await query([statement]))[0];
      return result?.results?.[0] ?? null;
    }
  };
}

const db = {
  prepare(sql) {
    return {
      bind(...params) { return prepared(sql, params); },
      async all() { return prepared(sql).all(); },
      async run() { return prepared(sql).run(); },
      async first() { return prepared(sql).first(); }
    };
  },
  async batch(items) {
    return query(items.map(item => item.statement));
  }
};

const priorityProfiles = KUFAR_PRIORITY_PROFILES
  .split(',')
  .map(x => x.trim())
  .filter(Boolean);

const group = KUFAR_GROUP === '0' || KUFAR_GROUP === '1'
  ? Number(KUFAR_GROUP)
  : null;

try {
  const result = await scan({BIR_DB: db, BIR_ADS_ARCHIVE_ENABLED, BIR_FX_SKIP_ENABLED}, group, priorityProfiles);
  console.log(JSON.stringify(result));
} finally {
  console.log(JSON.stringify({kufarBridgeD1Usage:usage}));
}

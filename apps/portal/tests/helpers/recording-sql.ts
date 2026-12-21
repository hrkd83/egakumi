import {
  DummyDriver, Kysely, MssqlAdapter, MssqlIntrospector, MssqlQueryCompiler,
  type CompiledQuery, type DatabaseConnection, type QueryResult,
} from "kysely";

/** SQL Server向けのクエリを生成し、合成データで応答します。 */
export function testDatabase(execute: (query: CompiledQuery) => unknown[]) {
  class RecordingDriver extends DummyDriver {
    override async acquireConnection(): Promise<DatabaseConnection> {
      return {
        async executeQuery<R>(query: CompiledQuery): Promise<QueryResult<R>> {
          return { rows: execute(query) as R[] };
        },
        async *streamQuery<R>(): AsyncIterableIterator<QueryResult<R>> { yield { rows: [] }; },
      };
    }
  }
  return new Kysely<Record<string, unknown>>({ dialect: {
    createDriver: () => new RecordingDriver(), createAdapter: () => new MssqlAdapter(),
    createQueryCompiler: () => new MssqlQueryCompiler(), createIntrospector: (db) => new MssqlIntrospector(db),
  } });
}

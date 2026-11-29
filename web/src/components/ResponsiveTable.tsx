import type { ComponentChildren } from 'preact';

export interface ResponsiveTableProps<Row> {
  id?: string;
  columns: Array<{ key: string; label: string; render: (row: Row) => ComponentChildren }>;
  rows: Row[];
  rowKey: (row: Row) => string;
  rowClass?: (row: Row) => string | undefined;
  loading?: boolean;
  empty?: string;
}
export function ResponsiveTable<Row>({ id, columns, rows, rowKey, rowClass, loading = false,
  empty = '暂无记录。' }: ResponsiveTableProps<Row>) {
  return <div className="table-wrap" aria-busy={loading}>
    <table className="responsive">
      <thead><tr>{columns.map((column) => <th scope="col" key={column.key}>{column.label}</th>)}</tr></thead>
      <tbody id={id}>
        {rows.map((row) => <tr key={rowKey(row)} className={rowClass?.(row)}>{columns.map((column) =>
          <td key={column.key} data-label={column.label}><div className="cell-value">{column.render(row)}</div></td>)}</tr>)}
        {!rows.length && <tr><td className="empty-cell" colSpan={columns.length}>
          {loading ? '正在读取，请稍候…' : empty}
        </td></tr>}
      </tbody>
    </table>
  </div>;
}
export default ResponsiveTable;

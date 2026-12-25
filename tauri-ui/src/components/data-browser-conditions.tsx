import { useMemo } from "react"
import { compareMetadata, comparisonLabels, type DataDetail } from "@/lib/data-browser"

export function TestConditionDiff({
  details,
  baselineRecordId,
}: {
  details: DataDetail[]
  baselineRecordId: string | null
}) {
  const diff = useMemo(
    () => compareMetadata(details, baselineRecordId),
    [details, baselineRecordId],
  )
  const labels = useMemo(() => comparisonLabels(details.map((d) => d.record)), [details])
  const changed = diff.rows.filter((r) => r.different)
  const incomplete = diff.rows.filter((r) => r.missing && !r.different)
  const same = diff.rows.filter((r) => !r.different && !r.missing)
  const table = (rows: typeof diff.rows) => (
    <div className="db-table-scroll">
      <table className="db-data-table db-condition-table">
        <thead>
          <tr>
            <th>参数</th>
            {details.map((d, index) => (
              <th key={d.record.id} data-record-id={d.record.id}>
                {labels.get(d.record.id)}
                {index === diff.baselineIndex && " · 基准"}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.key}>
              <td>
                {row.label}
                {row.identity && "（标识）"}
              </td>
              {row.cells.map((cell) => (
                <td key={cell.recordId} data-diff={cell.state}>
                  {cell.state === "different" && <span aria-label="与基准不同">≠ </span>}
                  {cell.value ?? "未记录"}
                  {cell.state === "no-baseline" && "（无基准）"}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
  return (
    <section className="db-condition-diff" aria-label="测试条件差异">
      <div className="db-chart-title">
        <strong>测试条件差异</strong>
      </div>
      <p role="status">
        {diff.differentCount ? `${diff.differentCount} 项不同` : "未发现差异"}
        {diff.missingCount > 0 && ` · ${diff.missingCount} 项缺失`}
        {diff.identityCount > 0 && ` · ${diff.identityCount} 项标识不同`}
      </p>
      {changed.length > 0 && table(changed)}
      {incomplete.length > 0 && (
        <details open>
          <summary>未记录字段（{incomplete.length}）</summary>
          {table(incomplete)}
        </details>
      )}
      {same.length > 0 && (
        <details>
          <summary>相同字段（{same.length}）</summary>
          {table(same)}
        </details>
      )}
    </section>
  )
}

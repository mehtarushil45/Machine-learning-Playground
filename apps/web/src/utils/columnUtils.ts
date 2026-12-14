import type { ColumnProfile } from '../types/dataset';

export function isColumnIdentifier(colName: string, profiles?: ColumnProfile[]): boolean {
  if (!colName) return false;
  const lower = colName.toLowerCase().trim();

  if (profiles) {
    const cp = profiles.find((c) => c.name === colName);
    if (cp?.type === 'identifier') return true;
  }

  return /^(?:id|_id|uuid|guid|pk|row_id|record_id|user_id|customer_id|client_id|account_id|order_id|transaction_id|student_id)$|(?:^|_)(?:id|uuid|guid|pk)$/.test(lower);
}

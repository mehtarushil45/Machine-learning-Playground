export const normalizeCodeInput = (raw: string): string => {
  if (!raw) return '';
  const s = raw.trim().toUpperCase().replace(/[\s-]/g, '');
  const lookalikes: Record<string, string> = {
    'А': 'A', 'В': 'B', 'С': 'C', 'Е': 'E', 'Н': 'H', 'К': 'K', 'М': 'M',
    'О': 'O', 'Р': 'P', 'Т': 'T', 'Х': 'X', 'У': 'Y',
    '０': '0', '１': '1', '２': '2', '３': '3', '４': '4',
    '５': '5', '６': '6', '７': '7', '８': '8', '９': '9',
  };
  return s.split('').map((c) => lookalikes[c] || c).join('');
};

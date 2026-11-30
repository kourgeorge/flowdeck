export const formatNumber = (value: number | null | undefined, decimals = 2): string => {
  if (value == null) return 'N/A';
  const absValue = Math.abs(value);
  const sign = value < 0 ? '-' : '';
  if (absValue >= 1e12) return `${sign}$${(absValue / 1e12).toFixed(decimals)}T`;
  if (absValue >= 1e9) return `${sign}$${(absValue / 1e9).toFixed(decimals)}B`;
  if (absValue >= 1e6) return `${sign}$${(absValue / 1e6).toFixed(decimals)}M`;
  if (absValue >= 1e3) return `${sign}$${(absValue / 1e3).toFixed(decimals)}K`;
  return `${sign}$${absValue.toFixed(decimals)}`;
};
export const formatSignedPercent = (value: number | null | undefined): string => {
  if (value == null) return 'N/A';
  return `${value >= 0 ? '+' : ''}${value.toFixed(2)}%`;
};
export const formatRatio = (value: number | null | undefined): string => value == null ? 'N/A' : value.toFixed(2);
export const formatPercent = (value: number | null | undefined): string => value == null ? 'N/A' : `${(value * 100).toFixed(2)}%`;

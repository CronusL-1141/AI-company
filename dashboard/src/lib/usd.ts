// Dollar amounts as the API writes them: decimal strings, so no digit is lost on the way.
// They are added up and rounded here as whole numbers, never as floats.

const DECIMAL = /^(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/;

/** An amount that is an estimate, marked as one; under a cent there is nothing left to round. */
export function estimated(amount: number, figure: string): string {
  return amount < 0.01 ? figure : `≈ ${figure}`;
}

/** To the cent with thousands separated; null when it is no amount above zero. */
export function formatUsd(value: string | null | undefined): string | null {
  if (typeof value !== 'string' || value.length > 1000) return null;
  const match = DECIMAL.exec(value);
  if (!match) return null;
  const exponent = Number(match[3] ?? 0);
  if (!Number.isSafeInteger(exponent)) return null;
  const digits = match[1] + (match[2] ?? '');
  const first = digits.search(/[1-9]/);
  if (first < 0) return null;
  const point = match[1].length + exponent;
  if (point - first <= -2) return '< $0.01';
  if (point > 100) return null;
  const boundary = point + 2;
  let cents = BigInt(digits.padEnd(boundary, '0').slice(0, boundary));
  if ((digits[boundary] ?? '0') >= '5') cents += 1n;
  const whole = (cents / 100n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return '$' + whole + '.' + (cents % 100n).toString().padStart(2, '0');
}

/** The service keeps amounts in 10^-12 dollars. */
const PLACES = 12;

/** The exact sum of decimal strings, itself one. */
export function sumUsd(values: string[]): string {
  const digits = values.reduce((sum, value) => sum + units(value), 0n).toString().padStart(PLACES + 1, '0');
  return `${digits.slice(0, -PLACES)}.${digits.slice(-PLACES)}`;
}

function units(value: string): bigint {
  const match = DECIMAL.exec(value);
  if (!match) throw new Error(`Not an amount: ${value}`);
  const [, whole, fraction = '', exponent = '0'] = match;
  return BigInt(whole + fraction) * 10n ** BigInt(PLACES + Number(exponent) - fraction.length);
}

/** For a headline or an axis: whole dollars, with cents below ten. */
export function roundUsd(amount: number): string {
  if (amount === 0) return '$0';
  if (amount < 0.01) return '< $0.01';
  return '$' + (amount < 10 ? amount.toFixed(2) : Math.round(amount).toLocaleString('en-US'));
}

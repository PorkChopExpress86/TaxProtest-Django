//! Decimal numbers as Python's `decimal.Decimal` reads, divides and writes them, exactly.

use std::cmp::Ordering;
use std::fmt;

/// The bounds of the exponent in Python's default context, in which a division rounds.
const LARGEST_EXPONENT: i64 = 999_999;
const SMALLEST_EXPONENT: i64 = -1_000_026;

/// The most decimals that PostgreSQL reads, and the exponent from which it reads no number, not
/// even zero. Both apply before it rounds to a column's own decimals.
const MOST_DECIMALS: i64 = 16_383;
const FIRST_UNREADABLE_EXPONENT: i64 = 1_073_741_823;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Magnitude {
    Finite { digits: u128, exponent: i64 },
    Infinite,
    NotANumber { signals: bool, payload: u128 },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PacsDecimal {
    negative: bool,
    magnitude: Magnitude,
}

impl From<i64> for PacsDecimal {
    fn from(value: i64) -> Self {
        Self {
            negative: value < 0,
            magnitude: Magnitude::Finite {
                digits: u128::from(value.unsigned_abs()),
                exponent: 0,
            },
        }
    }
}

fn digit_count(digits: u128) -> i64 {
    digits
        .checked_ilog10()
        .map_or(1, |count| i64::from(count) + 1)
}

impl PacsDecimal {
    /// `Decimal(text)`, for text without spaces around it, or `None` where Python refuses it.
    ///
    /// Python ignores an underscore anywhere, and reads no number from a character above 0x7F.
    /// `None` too for more digits than the types here hold, which a field is too narrow for.
    pub fn parse(text: &[u8]) -> Option<Self> {
        let text: Vec<u8> = text.iter().copied().filter(|&byte| byte != b'_').collect();
        let (negative, text) = match text.as_slice() {
            [b'-', rest @ ..] => (true, rest),
            [b'+', rest @ ..] => (false, rest),
            rest => (false, rest),
        };
        let magnitude = match text.first()? {
            b'0'..=b'9' | b'.' => Self::parse_finite(text)?,
            _ => Self::parse_special(text)?,
        };
        Some(Self {
            negative,
            magnitude,
        })
    }

    fn parse_finite(text: &[u8]) -> Option<Magnitude> {
        let mark = text.iter().position(|byte| matches!(byte, b'e' | b'E'));
        let (number, exponent) = match mark {
            Some(mark) => (&text[..mark], parse_exponent(&text[mark + 1..])?),
            None => (text, 0),
        };
        let point = number.iter().position(|&byte| byte == b'.');
        let (whole, fraction) = match point {
            Some(point) => (&number[..point], &number[point + 1..]),
            None => (number, &number[..0]),
        };
        if whole.is_empty() && fraction.is_empty() {
            return None;
        }
        let digits = parse_digits(fraction, parse_digits(whole, 0)?)?;
        let exponent = exponent.checked_sub(i64::try_from(fraction.len()).ok()?)?;
        Some(Magnitude::Finite { digits, exponent })
    }

    fn parse_special(text: &[u8]) -> Option<Magnitude> {
        let text = text.to_ascii_lowercase();
        if matches!(text.as_slice(), b"inf" | b"infinity") {
            return Some(Magnitude::Infinite);
        }
        let (signals, payload) = match text.strip_prefix(b"snan") {
            Some(payload) => (true, payload),
            None => (false, text.strip_prefix(b"nan")?),
        };
        let payload = parse_digits(payload, 0)?;
        Some(Magnitude::NotANumber { signals, payload })
    }

    pub fn is_finite(&self) -> bool {
        matches!(self.magnitude, Magnitude::Finite { .. })
    }

    /// Whether it is a finite number without a fraction, such as 7.0 or 2E3.
    pub fn is_whole(&self) -> bool {
        let Magnitude::Finite { digits, exponent } = self.magnitude else {
            return false;
        };
        digits == 0
            || exponent >= 0
            || u32::try_from(-exponent)
                .ok()
                .and_then(|places| 10_u128.checked_pow(places))
                .is_some_and(|unit| digits.is_multiple_of(unit))
    }

    /// The quotient that Python's default context gives, with its traps off.
    ///
    /// Like every exact quotient it has no more trailing zeros than the dividend's exponent asks
    /// for, so 5000.0 and 5000.00 divided by 10,000 are both 0.5.
    pub fn divided_by_power_of_ten(self, places: u32) -> Self {
        let magnitude = match self.magnitude {
            Magnitude::Infinite => Magnitude::Infinite,
            Magnitude::NotANumber { payload, .. } => Magnitude::NotANumber {
                signals: false,
                payload,
            },
            Magnitude::Finite { digits, exponent } => {
                divide(digits, exponent, exponent - i64::from(places))
            }
        };
        Self { magnitude, ..self }
    }

    /// The exponent of its first digit.
    fn adjusted(digits: u128, exponent: i64) -> i64 {
        exponent + digit_count(digits) - 1
    }
}

fn divide(mut digits: u128, wanted: i64, mut exponent: i64) -> Magnitude {
    if digits == 0 {
        let exponent = wanted.clamp(SMALLEST_EXPONENT, LARGEST_EXPONENT);
        return Magnitude::Finite { digits, exponent };
    }
    while exponent < wanted && digits.is_multiple_of(10) {
        digits /= 10;
        exponent += 1;
    }
    if PacsDecimal::adjusted(digits, exponent) > LARGEST_EXPONENT {
        return Magnitude::Infinite;
    }
    if exponent < SMALLEST_EXPONENT {
        digits = u32::try_from(SMALLEST_EXPONENT - exponent)
            .ok()
            .and_then(|places| 10_u128.checked_pow(places))
            .map_or(0, |unit| {
                let (quotient, rest) = (digits / unit, digits % unit);
                let rounds_up = match rest.cmp(&(unit / 2)) {
                    Ordering::Less => false,
                    Ordering::Equal => quotient % 2 == 1,
                    Ordering::Greater => true,
                };
                quotient + u128::from(rounds_up)
            });
        exponent = SMALLEST_EXPONENT;
    }
    Magnitude::Finite { digits, exponent }
}

fn parse_digits(text: &[u8], before: u128) -> Option<u128> {
    text.iter().try_fold(before, |number, byte| {
        let digit = byte.is_ascii_digit().then(|| byte - b'0')?;
        number.checked_mul(10)?.checked_add(u128::from(digit))
    })
}

fn parse_exponent(text: &[u8]) -> Option<i64> {
    let (negative, digits) = match text {
        [b'-', rest @ ..] => (true, rest),
        [b'+', rest @ ..] => (false, rest),
        rest => (false, rest),
    };
    if digits.is_empty() {
        return None;
    }
    let exponent = i64::try_from(parse_digits(digits, 0)?).ok()?;
    Some(if negative { -exponent } else { exponent })
}

/// As Python's `str`.
impl fmt::Display for PacsDecimal {
    fn fmt(&self, out: &mut fmt::Formatter<'_>) -> fmt::Result {
        if self.negative {
            out.write_str("-")?;
        }
        let (digits, exponent) = match self.magnitude {
            Magnitude::Infinite => return out.write_str("Infinity"),
            Magnitude::NotANumber { signals, payload } => {
                out.write_str(if signals { "sNaN" } else { "NaN" })?;
                return if payload == 0 {
                    Ok(())
                } else {
                    write!(out, "{payload}")
                };
            }
            Magnitude::Finite { digits, exponent } => (digits, exponent),
        };
        let first = Self::adjusted(digits, exponent);
        if exponent == 0 {
            return write!(out, "{digits}");
        }
        let text = digits.to_string();
        if exponent < 0 && first >= -6 {
            // Few enough decimals for every number here.
            let places = exponent.unsigned_abs() as usize;
            return match text.len().checked_sub(places) {
                Some(whole @ 1..) => write!(out, "{}.{}", &text[..whole], &text[whole..]),
                _ => write!(out, "0.{text:0>places$}"),
            };
        }
        let (whole, fraction) = text.split_at(1);
        out.write_str(whole)?;
        if !fraction.is_empty() {
            write!(out, ".{fraction}")?;
        }
        write!(out, "E{first:+}")
    }
}

/// A column of PostgreSQL holds the numbers between these two, which it does not hold itself.
#[derive(Clone, Copy, Debug)]
pub struct Limits {
    pub low: PacsDecimal,
    pub high: PacsDecimal,
}

impl Limits {
    /// Whether PostgreSQL stores `number` in the column. A NaN is left to other checks.
    pub fn hold(&self, number: &PacsDecimal) -> bool {
        let Magnitude::Finite { digits, exponent } = number.magnitude else {
            return !matches!(number.magnitude, Magnitude::Infinite);
        };
        let first = PacsDecimal::adjusted(digits, exponent);
        compare(&self.low, number) == Ordering::Less
            && compare(number, &self.high) == Ordering::Less
            && ((-9_999..10_000).contains(&first)
                || (-MOST_DECIMALS..FIRST_UNREADABLE_EXPONENT).contains(&exponent))
    }
}

/// The order of two finite numbers.
fn compare(left: &PacsDecimal, right: &PacsDecimal) -> Ordering {
    let signed = |number: &PacsDecimal| match number.magnitude {
        Magnitude::Finite { digits, exponent } if digits > 0 => {
            (if number.negative { -1 } else { 1 }, digits, exponent)
        }
        _ => (0, 0, 0),
    };
    let (left_sign, left_digits, left_exponent) = signed(left);
    let (right_sign, right_digits, right_exponent) = signed(right);
    if left_sign != right_sign || left_sign == 0 {
        return left_sign.cmp(&right_sign);
    }
    let magnitude = PacsDecimal::adjusted(left_digits, left_exponent)
        .cmp(&PacsDecimal::adjusted(right_digits, right_exponent))
        .then_with(|| {
            // Both start at the same power of ten, so only their digits count.
            let (left_count, right_count) = (digit_count(left_digits), digit_count(right_digits));
            let widen = |digits: u128, by: i64| digits * 10_u128.pow(by.max(0) as u32);
            widen(left_digits, right_count - left_count)
                .cmp(&widen(right_digits, left_count - right_count))
        });
    if left_sign < 0 {
        magnitude.reverse()
    } else {
        magnitude
    }
}

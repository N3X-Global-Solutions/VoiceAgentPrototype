/** Characters that are easy to read out and type: no 0/o or 1/l/i. Matches the server's generator. */
const ALPHABET = 'abcdefghjkmnpqrstuvwxyz23456789'

/** A password like "k7mq-x4tp-9wfr" (about 59 bits), generated in the browser for the onboarding form. */
export function generatePassword(): string {
  const bytes = crypto.getRandomValues(new Uint32Array(12))
  const chars = Array.from(bytes, (b) => ALPHABET[b % ALPHABET.length])
  return [0, 4, 8].map((i) => chars.slice(i, i + 4).join('')).join('-')
}

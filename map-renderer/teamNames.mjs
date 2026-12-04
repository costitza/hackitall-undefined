// Shared by player displays, the organizer dashboard and map legends.
// Keep validation aligned with the server's DisplayNameValidator.
const forbidden = /[\p{Cc}\p{Cs}\p{Zl}\p{Zp}\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/u;
const visible = /[\p{L}\p{N}\p{P}\p{S}]/u;
const blankFillers = /[\u115f\u1160\u2800\u3164\uffa0]/u;

export function validateDisplayName(raw) {
  if (typeof raw !== 'string' || forbidden.test(raw))
    return { error: 'Display names cannot contain control or text-direction characters.' };
  const name = raw.normalize('NFC').replace(/^\p{White_Space}+|\p{White_Space}+$/gu, '');
  const characters = Array.from(name);
  if (characters.length > 40) return { error: 'Display names must contain at most 40 characters.' };
  if (!characters.some(character => visible.test(character) && !blankFillers.test(character)))
    return { error: 'Display names must contain at least one visible character.' };
  return { name, error: '' };
}

export function displayNameKey(name) {
  return name.replace(/[\p{Cf}\u034f\u180b-\u180d\u180f\ufe00-\ufe0f\u{e0100}-\u{e01ef}]/gu, '')
    .normalize('NFKC').toUpperCase().normalize('NFKC')
    .replace(/[\p{White_Space}\u115f\u1160\u2800\u3164\uffa0]+/gu, ' ').trim();
}

// This is an early UI check; the server checks its current roster under the game lock.
export function displayNameTaken(name, team, displayNames = {}) {
  const key = displayNameKey(name);
  return Object.entries(displayNames).some(([other, displayName]) => other !== team
    && (key === displayNameKey(other) || key === displayNameKey(displayName ?? other)));
}

// Persisted names from older servers also pass through these rules before display.
export function displayNameFor(team, displayNames = {}) {
  if (team == null) return 'Unowned';
  const result = validateDisplayName(Object.hasOwn(displayNames, team) ? displayNames[team] : team);
  return result.error ? team : result.name;
}

export function formatTeamName(team, displayNames = {}) {
  const displayName = displayNameFor(team, displayNames);
  // Isolate natural RTL text, keeping the authoritative team name at the beginning.
  return team == null || displayName === team ? displayName : team + ' · \u2068' + displayName + '\u2069';
}

# Sotto

Sotto keeps saved narrations in each account's Library.

## Language

**Account**: Identifies a Sotto user and their Library.

**Sign-in session**: A browser sign-in associated with an Account and its session
generation.

**Session generation**: The value checked to decide whether a sign-in session is
still current.

**Library**: An account's collection of saved narrations.

**Library entry**: A filename-keyed audio file with optional source, display-title
and provenance sidecars. The filename identifies the entry, its title can change,
and its audio timestamp is the sync rename revision.

**Share link**: A revocable, read-only link to an owner's filename-keyed Library
entry. It may also grant access to the entry's source.

**Narration job**: A server-side request to turn submitted text into audio.
It has its own progress and restart state. Saving its result creates a separate
Library entry.

**Narration text**: The cleaned wording of a Narration job’s source Markdown.
Sotto counts its words for progress and divides it into ordered chunks for synthesis.

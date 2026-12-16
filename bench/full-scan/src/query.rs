//! A view's inputs (SEDQUCLM) and their compiled form.
//!
//! Semantics (the oracle, `oracle/oracle.py`, implements the same in SQL):
//! - Bytes come from object versions (`kind = 'file'`) live at the scan (`vf ≤ ts < vt`), under `path`.
//! - **Search** (`q`): a name term (`{"t": …}`, lowercase substring of a path segment; `^q`, `q$`, `^q$` anchor it to
//!   the segment's start / end / whole) matches a file when some segment of its full path matches, so a folder's match
//!   covers its subtree. A path term (`{"p": "a/b"}`) matches when the lowercase path holds it (`^` / `$` anchor its ends
//!   to segment boundaries). A literal (`{"lit": {"text": …, "start": …, "end": …}}`, what the Worker's `sub` matcher
//!   becomes) is either, by its `/`, its anchors given apart: a `^` or `$` in its text is that character. A regex
//!   (`{"re": …}`) is searched in each lowercase segment. `and` / `or` / `not` combine them per file. The root (`""`) has
//!   no segment: no name term holds there, even one every segment holds (`{"t": "$"}`, an empty end-anchored term).
//! - **Owners**: a file's slices are its `us` (`''` → no owner; a name → that owner, all bytes; JSON → each entry, plus
//!   the unnamed rest when positive). `{"in": [...]}` sums the named owners' slices (`""` = no owner), `{"not_in": …}`
//!   the others'; a file counts when it holds a selected slice.
//! - **Classes**: each of the store's class columns where positive (`c2..c4` by default; `classes.rs`), class 1 the
//!   rest when positive (a file with neither: class 1, 0 B). A query names classes by id; one the store doesn't hold is
//!   an error.
//! - Owners and classes together: per file, the class filter gates the owner sum when the file is in one class, else
//!   the owner filter gates the class sum when it has one owner; a file with several of both is an error.
//! - **Staged**: only files at or under one of the prefixes.
//! - The answer: every node at depths `1..=depth` below `path` whose bytes (the larger side's, in a diff) are at least
//!   `min_ppm` millionths of the view's total (the larger side's), nonempty; each node's bytes and files per side; and
//!   per kept node above the deepest level (and `path` itself) the rest its kept children leave, when nonzero.
//! - **Ages** (`ages`, a view's): per kept node and the folder, `mtime` = the max `mtime` (> 0) of the object versions
//!   it sums (live at the scan, passing every filter), and `last_read` = its own path's read day at the scan (a
//!   directory's or an object's row; the root's: its depth-1 rows' max), whatever the filters.
//! - **Owner regions** (`owner_regions`, the live ledger's effective bands, specs/vm-mode.md §2.1): `[{prefix, owner}]`,
//!   each a path (a directory's subtree, its own versions included, or an object path's versions). A file under one
//!   belongs wholly to the innermost region holding it: to its `owner` (one slice of all its bytes), or, where that is
//!   `null` (a release), to its own slices as above. A file under none keeps its own slices. An `owners` selection
//!   applies to these effective owners; nothing else changes.
//! - **Breakdowns** (`breakdown`, a view's): per drawn node, its bytes by effective owner and by class, as the index
//!   reader's `owners` / `class_bytes`, and under a class scope its objects as the index reader apportions them
//!   (`brk.rs`).

use serde::{Deserialize, Serialize};

use crate::dict::{lower_of, Bitset, Dict, Pat};
use crate::index::Index;
use crate::util::{err, Result};

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Expr {
    T(String),
    P(String),
    /// A literal with its anchors apart from its text (the Worker's `sub` matcher, `serve.rs` `matcher`), so a `^` or `$`
    /// in `text` is that character: with a `/`, a path term (`P`'s anchoring), else a name term (`T`'s). `T` and `P` read
    /// a leading `^` / trailing `$` as anchors, and can't say "the character `$` at the end".
    Lit {
        text: String,
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        start: bool,
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        end: bool,
    },
    Re(String),
    And(Vec<Expr>),
    Or(Vec<Expr>),
    Not(Box<Expr>),
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum OwnerSel {
    In(Vec<String>),
    NotIn(Vec<String>),
}

/// One of the live ledger's effective bands (`Query::owner_regions`): every file at or under `prefix` is wholly
/// `owner`'s (`None`: a release, the files' own slices), unless a region nested in it says otherwise.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct Region {
    pub prefix: String,
    #[serde(default)]
    pub owner: Option<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Query {
    pub id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scan: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub from: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub to: Option<String>,
    #[serde(default)]
    pub path: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub q: Option<Expr>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owners: Option<OwnerSel>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub classes: Option<Vec<u8>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub staged: Option<Vec<String>>,
    /// The live ledger's effective bands (the module doc): which owner a file's bytes are under.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_regions: Option<Vec<Region>>,
    #[serde(default)]
    pub depth: u8,
    #[serde(default)]
    pub min_ppm: u64,
    /// The cell rule (specs/vm-mode.md §2.2); when given, `depth` and `min_ppm` are unused.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cell: Option<crate::cell::Cell>,
    /// Answer an unfiltered view from directories' rolled-up rows (each node's own row at the scan) instead of summing
    /// object versions: a walk of the depth window only.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub dirs: bool,
    /// Also each node's ages (a view's, not a diff's; the slim pass only): its newest write, the max over its live
    /// object versions that pass the query's filters, and its own read day at the scan (`slim.rs`).
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub ages: bool,
    /// Also each drawn node's breakdown (a view's, not a diff's; the slim pass only, `brk.rs`).
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub breakdown: bool,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub tags: Vec<String>,
}

pub struct PathAtom {
    pub bit: u32,
    /// Per part, the names satisfying it (first: ends with, or equals when `^`; middle: equals; last: starts with, or
    /// equals when `$`).
    pub parts: Vec<Bitset>,
}

pub struct Search {
    pub name_atoms: Vec<(u32, Bitset)>,
    pub path_atoms: Vec<PathAtom>,
    /// `lut[mask]`: the expression's value for that set of matching atoms.
    pub lut: Vec<bool>,
    /// `pos_lut[mask]`: its positive part's (`eval_pos`: every `not` term taken as true). A **match root** is the
    /// shallowest path at or under the folder where it holds and the expression holds too: the Worker's query is
    /// `(OR of ANDs) AND NOT (any of …)`, so that is the outermost path the query matches, as the index reader lists them
    /// (`site/functions/_lib/view.ts`, specs/vm-mode.md §4.2 `matched`). The expression's other failures under a root are
    /// its **excluded** paths (the outermost ones under it a negative holds).
    pub pos_lut: Vec<bool>,
    /// Dictionary bytes the atoms scanned.
    pub dict_bytes: u64,
}

pub struct Compiled {
    pub sa: u16,
    pub sb: Option<u16>,
    /// `path`'s depth and its subtree's rows (its own versions excluded).
    pub dp: u8,
    pub lo: usize,
    pub hi: usize,
    pub path: String,
    pub maxd: u8,
    pub min_ppm: u64,
    pub search: Option<Search>,
    pub owners: Option<Vec<bool>>,
    /// Bit k for class slot k (`classes.rs`).
    pub classes: Option<u8>,
    /// Merged `[first, last]` row spans of the staged prefixes.
    pub staged: Option<Vec<(u32, u32)>>,
    pub dirs: bool,
}

impl Compiled {
    pub fn filtered(&self) -> bool {
        self.owners.is_some() || self.classes.is_some() || self.staged.is_some()
    }
}

fn leaves<'a>(e: &'a Expr, out: &mut Vec<&'a Expr>) {
    match e {
        Expr::And(xs) | Expr::Or(xs) => xs.iter().for_each(|x| leaves(x, out)),
        Expr::Not(x) => leaves(x, out),
        leaf => out.push(leaf),
    }
}

fn eval(e: &Expr, mask: u32, next: &mut u32) -> bool {
    match e {
        Expr::And(xs) => xs.iter().fold(true, |acc, x| eval(x, mask, next) && acc),
        Expr::Or(xs) => xs.iter().fold(false, |acc, x| eval(x, mask, next) || acc),
        Expr::Not(x) => !eval(x, mask, next),
        _ => {
            let b = mask >> *next & 1 != 0;
            *next += 1;
            b
        }
    }
}

/// `eval` with every `not` term taken as true (its atoms still consumed): the expression's positive part.
fn eval_pos(e: &Expr, mask: u32, next: &mut u32) -> bool {
    match e {
        Expr::And(xs) => xs.iter().fold(true, |acc, x| eval_pos(x, mask, next) && acc),
        Expr::Or(xs) => xs.iter().fold(false, |acc, x| eval_pos(x, mask, next) || acc),
        Expr::Not(x) => {
            eval(x, mask, next);
            true
        }
        _ => {
            let b = mask >> *next & 1 != 0;
            *next += 1;
            b
        }
    }
}

/// A term's text, lowercase, and its anchors: a leading `^` (the segment's start) and a trailing `$` (its end) stripped.
fn split_anchors(t: &str) -> (String, bool, bool) {
    let l = lower_of(t);
    let (s, a) = match l.strip_prefix('^') {
        Some(r) => (r, true),
        None => (l.as_str(), false),
    };
    let (s, z) = match s.strip_suffix('$') {
        Some(r) => (r, true),
        None => (s, false),
    };
    (s.to_string(), a, z)
}

/// A name term's predicate on a segment: `s` anywhere, or anchored to its start (`a`) / end (`z`).
fn pat(s: String, a: bool, z: bool) -> Pat {
    match (a, z) {
        (true, true) => Pat::Equals(s),
        (true, false) => Pat::Starts(s),
        (false, true) => Pat::Ends(s),
        (false, false) => Pat::Contains(s),
    }
}

/// A name term's predicate: `^`/`$` anchors to the segment's start / end.
pub fn name_pat(t: &str) -> Pat {
    let (s, a, z) = split_anchors(t);
    pat(s, a, z)
}

/// A search expression's atoms matched against the dictionary (`parts` parallel pieces) and its truth table.
pub fn compile_search(dict: &Dict, e: &Expr, parts: usize) -> Result<Search> {
    let mut ls = Vec::new();
    leaves(e, &mut ls);
    if ls.len() > 16 {
        return err("more than 16 search atoms");
    }
    let mut name_atoms = Vec::new();
    let mut path_atoms = Vec::new();
    let mut dict_bytes = 0u64;
    for (bit, leaf) in ls.iter().enumerate() {
        let bit = bit as u32;
        // The term's lowercase text, its anchors, and whether a `/` in it makes it a path term.
        let (s, a, z, path) = match leaf {
            Expr::T(t) => {
                let (s, a, z) = split_anchors(t);
                (s, a, z, false)
            }
            Expr::P(p) => {
                let (s, a, z) = split_anchors(p);
                (s, a, z, true)
            }
            Expr::Lit { text, start, end } => (lower_of(text), *start, *end, true),
            Expr::Re(r) => {
                let re = regex::bytes::Regex::new(r)?;
                name_atoms.push((bit, dict.regex_bitset(&re, parts)));
                dict_bytes += dict.lower.len() as u64;
                continue;
            }
            _ => unreachable!(),
        };
        let segs: Vec<&str> = s.split('/').collect();
        if !path || segs.len() < 2 {
            // No `/`: a name term.
            name_atoms.push((bit, dict.bitset(&pat(s.clone(), a, z), parts)));
            dict_bytes += dict.lower.len() as u64;
            continue;
        }
        let k = segs.len();
        let pats: Vec<Pat> = segs
            .iter()
            .enumerate()
            .map(|(j, s)| {
                let s = s.to_string();
                if j == 0 {
                    if a { Pat::Equals(s) } else { Pat::Ends(s) }
                } else if j == k - 1 {
                    if z { Pat::Equals(s) } else { Pat::Starts(s) }
                } else {
                    Pat::Equals(s)
                }
            })
            .collect();
        let parts_bs = pats.iter().map(|p| dict.bitset(p, parts)).collect();
        dict_bytes += dict.lower.len() as u64 * k as u64;
        path_atoms.push(PathAtom { bit, parts: parts_bs });
    }
    if path_atoms.iter().any(|a| a.parts.len() > 32) {
        return err("a path term of more than 32 segments");
    }
    let lut = (0..1u32 << ls.len()).map(|m| eval(e, m, &mut 0)).collect();
    let pos_lut = (0..1u32 << ls.len()).map(|m| eval_pos(e, m, &mut 0)).collect();
    Ok(Search { name_atoms, path_atoms, lut, pos_lut, dict_bytes })
}

/// Per owner id, whether the selection keeps it.
pub fn compile_owners(owners: &[String], sel: &OwnerSel) -> Vec<bool> {
    let (names, keep) = match sel {
        OwnerSel::In(v) => (v, true),
        OwnerSel::NotIn(v) => (v, false),
    };
    owners.iter().map(|o| names.contains(o) == keep).collect()
}

/// A query's classes as the index's slot bits (`classes.rs`): bit k for slot k; a class the store doesn't hold is an
/// error.
pub fn compile_classes(slots: &[u8], v: &[u8]) -> Result<u8> {
    crate::classes::mask(slots, v)
}

pub fn compile(idx: &Index, q: &Query, parts: usize) -> Result<Compiled> {
    let scan = |id: &str| idx.scan(id).ok_or_else(|| format!("no scan {id}"));
    let (sa, sb) = match (&q.scan, &q.from, &q.to) {
        (Some(s), None, None) => (scan(s)?, None),
        (None, Some(a), Some(b)) => (scan(a)?, Some(scan(b)?)),
        _ => return err(format!("{}: give `scan`, or `from` and `to`", q.id)),
    };
    if q.depth == 0 {
        return err("depth must be ≥ 1");
    }
    let (dp, lo, hi) = if q.path.is_empty() {
        (0u8, 0usize, idx.n())
    } else {
        let g = idx.find(&q.path).ok_or_else(|| format!("{}: no path {}", q.id, q.path))?;
        (idx.depth[g], idx.group_end(g), idx.end[g] as usize + 1)
    };
    let search = q.q.as_ref().map(|e| compile_search(&idx.dict, e, parts)).transpose()?;
    let owners = q.owners.as_ref().map(|sel| compile_owners(&idx.owners, sel));
    let classes = q.classes.as_ref().map(|v| compile_classes(&idx.classes, v)).transpose()?;
    let staged = q.staged.as_ref().map(|ps| {
        let mut iv: Vec<(u32, u32)> = ps.iter().filter_map(|p| idx.find(p)).map(|g| (g as u32, idx.end[g])).collect();
        iv.sort_unstable();
        let mut out: Vec<(u32, u32)> = Vec::new();
        for (a, b) in iv {
            match out.last_mut() {
                Some(l) if a <= l.1 + 1 => l.1 = l.1.max(b),
                _ => out.push((a, b)),
            }
        }
        out
    });
    if q.dirs && (q.q.is_some() || q.owners.is_some() || q.classes.is_some() || q.staged.is_some()) {
        return err(format!("{}: directory totals answer only unfiltered views", q.id));
    }
    if q.owner_regions.is_some() || q.breakdown {
        return err(format!("{}: owner regions and breakdowns are the slim pass's (`slim_scan`, `brk`)", q.id));
    }
    Ok(Compiled {
        dirs: q.dirs,
        sa,
        sb,
        dp,
        lo,
        hi,
        path: q.path.clone(),
        maxd: dp.saturating_add(q.depth),
        min_ppm: q.min_ppm,
        search,
        owners,
        classes,
        staged,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn expr_json() {
        let e: Expr = serde_json::from_str(r#"{"and": [{"t": "ckpt"}, {"not": {"p": "a/b"}}, {"re": "^x"}]}"#).unwrap();
        assert_eq!(e, Expr::And(vec![Expr::T("ckpt".into()), Expr::Not(Box::new(Expr::P("a/b".into()))), Expr::Re("^x".into())]));
        let o: OwnerSel = serde_json::from_str(r#"{"not_in": ["a", ""]}"#).unwrap();
        assert_eq!(o, OwnerSel::NotIn(vec!["a".into(), "".into()]));
    }

    #[test]
    fn lut() {
        let e = Expr::And(vec![Expr::T("a".into()), Expr::Not(Box::new(Expr::Or(vec![Expr::T("b".into()), Expr::T("c".into())])))]);
        let got: Vec<bool> = (0..8).map(|m| eval(&e, m, &mut 0)).collect();
        assert_eq!(got, vec![false, true, false, false, false, false, false, false]);
    }

    #[test]
    fn positive_part() {
        // a AND NOT (b OR c): the positive part is `a`; the negatives' atoms are still consumed (bits 1, 2).
        let e = Expr::And(vec![Expr::T("a".into()), Expr::Not(Box::new(Expr::Or(vec![Expr::T("b".into()), Expr::T("c".into())])))]);
        let pos: Vec<bool> = (0..8).map(|m| eval_pos(&e, m, &mut 0)).collect();
        assert_eq!(pos, vec![false, true, false, true, false, true, false, true]);
        // Negatives alone: everything is positive (the folder is the one match root).
        let only = Expr::Not(Box::new(Expr::T("b".into())));
        assert_eq!((0..2).map(|m| eval_pos(&only, m, &mut 0)).collect::<Vec<_>>(), vec![true, true]);
        // (a AND x) OR y, no negatives: the expression itself.
        let or = Expr::Or(vec![Expr::And(vec![Expr::T("a".into()), Expr::T("x".into())]), Expr::T("y".into())]);
        assert_eq!((0..8).map(|m| eval_pos(&or, m, &mut 0)).collect::<Vec<_>>(), (0..8).map(|m| eval(&or, m, &mut 0)).collect::<Vec<_>>());
    }

    #[test]
    fn anchors() {
        assert_eq!(
            ["^Ab", "ab$", "^ab$", "aB"].iter().map(|t| name_pat(t)).collect::<Vec<_>>(),
            vec![Pat::Starts("ab".into()), Pat::Ends("ab".into()), Pat::Equals("ab".into()), Pat::Contains("ab".into())]
        );
    }

    #[test]
    fn literals() {
        // A literal's anchors are its fields: `$` and `^` in its text are characters (the Worker's `"a$"`, `\^x`, `$`).
        let lit = |text: &str, start: bool, end: bool| Expr::Lit { text: text.into(), start, end };
        let e: Expr = serde_json::from_str(r#"{"lit": {"text": "A$"}}"#).unwrap();
        assert_eq!(e, lit("A$", false, false));
        assert_eq!(serde_json::to_string(&lit("x", true, false)).unwrap(), r#"{"lit":{"text":"x","start":true}}"#);
        let names: Vec<Box<str>> = ["$", "^x", "a$", "a$b", "ab", "x", "y$"].iter().map(|s| Box::from(*s)).collect();
        let dict = Dict::build(&names);
        let hits = |e: &Expr| -> Vec<String> {
            let s = compile_search(&dict, e, 1).unwrap();
            let bs = &s.name_atoms[0].1;
            (0..dict.len() as u32).filter(|&i| bs.get(i)).map(|i| String::from_utf8_lossy(dict.lower(i)).into_owned()).collect()
        };
        let sorted = |mut v: Vec<&str>| {
            v.sort();
            v.into_iter().map(String::from).collect::<Vec<_>>()
        };
        assert_eq!(hits(&lit("$", false, false)), sorted(vec!["$", "a$", "a$b", "y$"]));
        assert_eq!(hits(&lit("a$", false, false)), sorted(vec!["a$", "a$b"]));
        assert_eq!(hits(&lit("$", true, false)), sorted(vec!["$"]));
        assert_eq!(hits(&lit("^x", false, false)), sorted(vec!["^x"]));
        assert_eq!(hits(&lit("x", true, true)), sorted(vec!["x"]));
        // The in-band form reads them as anchors: `$` alone is every name (an empty end-anchored term), `a$` a name
        // ending `a` (none here).
        assert_eq!(hits(&Expr::T("$".into())).len(), names.len());
        assert_eq!(hits(&Expr::T("a$".into())), Vec::<String>::new());
    }
}

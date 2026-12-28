//! The Data Relay Control Runtime data plane.
//!
//! The Python control plane (API, UI, RBAC, governance, configuration) hands
//! this crate whole batches of events plus the persisted configuration of a
//! Route stage. Everything that touches event payloads happens here:
//! extraction, field mapping, unknown-field pass-through and so on.
//!
//! All operations are pure functions over [`drc_core::Value`], whose containers
//! are copy-on-write, so isolating an event per Route costs nothing until a
//! stage actually changes it.

#![forbid(unsafe_code)]

pub mod enrich;
pub mod error;
pub mod extract;
pub mod mapping;
pub mod pass_through;
pub mod paths;
pub mod transform;

pub use error::{ErrorKind, PlaneError};

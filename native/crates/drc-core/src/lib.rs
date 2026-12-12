//! Core value model and JSON codec for the Data Relay Control data plane.
//!
//! The data plane processes events as [`Value`] trees. Containers are
//! reference-counted and copy-on-write, so isolating an event per Route is an
//! O(1) clone until a stage actually mutates it.

#![forbid(unsafe_code)]

pub mod json;
pub mod pyfloat;
pub mod pystr;
pub mod value;

pub use value::{Map, Opaque, Value, new_map};

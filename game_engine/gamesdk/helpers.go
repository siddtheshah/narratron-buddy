package gamesdk

import (
	"crypto/rand"
	"fmt"
	"math/big"
	"reflect"
)

// Map applies fn to every element of xs, returning a new slice.
// Transpiles to CEL: xs.map(x, <body>).
func Map[T any, U any](xs []T, fn func(T) U) []U {
	out := make([]U, len(xs))
	for i, x := range xs {
		out[i] = fn(x)
	}
	return out
}

// Filter returns a new slice containing elements of xs for which fn returns true.
// Transpiles to CEL: xs.filter(x, <body>).
func Filter[T any](xs []T, fn func(T) bool) []T {
	out := make([]T, 0, len(xs))
	for _, x := range xs {
		if fn(x) {
			out = append(out, x)
		}
	}
	return out
}

// Exists returns true if fn returns true for at least one element of xs.
// Transpiles to CEL: xs.exists(x, <body>).
func Exists[T any](xs []T, fn func(T) bool) bool {
	for _, x := range xs {
		if fn(x) {
			return true
		}
	}
	return false
}

// All returns true if fn returns true for every element of xs.
// Transpiles to CEL: xs.all(x, <body>).
func All[T any](xs []T, fn func(T) bool) bool {
	for _, x := range xs {
		if !fn(x) {
			return false
		}
	}
	return true
}

// String converts an int, bool, or string to its CEL string representation.
// Transpiles to CEL: string(v).
func String(v any) string {
	return fmt.Sprint(v)
}

// Int converts a bool or int to an integer (matching Narratron's int(bool) CEL overload).
// Transpiles to CEL: int(v).
func Int(v any) int {
	switch x := v.(type) {
	case int:
		return x
	case int64:
		return int(x)
	case bool:
		if x {
			return 1
		}
		return 0
	default:
		panic(fmt.Sprintf("gamesdk.Int: unsupported type %T", v))
	}
}

// Bool converts a bool to a bool (mirrors CEL bool()).
// Transpiles to CEL: bool(v).
func Bool(v bool) bool {
	return v
}

// RandomInt returns a uniformly random integer in [min, max] inclusive.
// Transpiles to CEL: random_int(min, max).
func RandomInt(min, max int) int {
	if min > max {
		panic(fmt.Sprintf("gamesdk.RandomInt: min (%d) > max (%d)", min, max))
	}
	if min == max {
		return min
	}
	span := big.NewInt(int64(max - min + 1))
	n, err := rand.Int(rand.Reader, span)
	if err != nil {
		panic(err)
	}
	return min + int(n.Int64())
}

// In reports whether elem is present in list.
// Transpiles to CEL: (elem in list).
func In[T comparable](elem T, list []T) bool {
	for _, item := range list {
		if item == elem {
			return true
		}
	}
	return false
}

// InMap reports whether key is present in map m.
// Transpiles to CEL: (key in m).
func InMap[K comparable, V any](key K, m map[K]V) bool {
	_, ok := m[key]
	return ok
}

// HasField reports whether the named JSON field is present on struct or map obj.
// On structs, pointer/interface fields with json:",omitempty" are considered absent when nil.
// Transpiles to CEL: (field in obj).
func HasField(obj any, field string) bool {
	if obj == nil {
		return false
	}
	v := reflect.ValueOf(obj)
	for v.Kind() == reflect.Pointer || v.Kind() == reflect.Interface {
		if v.IsNil() {
			return false
		}
		v = v.Elem()
	}
	switch v.Kind() {
	case reflect.Map:
		if v.Type().Key().Kind() != reflect.String {
			return false
		}
		return v.MapIndex(reflect.ValueOf(field)).IsValid()
	case reflect.Struct:
		t := v.Type()
		for i := 0; i < t.NumField(); i++ {
			f := t.Field(i)
			if !f.IsExported() {
				continue
			}
			name, include := jsonFieldName(f)
			if !include || name != field {
				continue
			}
			fv := v.Field(i)
			if jsonOmitempty(f) && (fv.Kind() == reflect.Pointer || fv.Kind() == reflect.Interface) && fv.IsNil() {
				return false
			}
			return true
		}
	}
	return false
}

// Append returns a new slice with elem appended to list.
// Transpiles to CEL: (list + [elem]).
func Append[T any](list []T, elem T) []T {
	out := make([]T, len(list)+1)
	copy(out, list)
	out[len(list)] = elem
	return out
}

// Concat returns a new slice concatenating a and b.
// Transpiles to CEL: (a + b).
func Concat[T any](a, b []T) []T {
	out := make([]T, len(a)+len(b))
	copy(out, a)
	copy(out[len(a):], b)
	return out
}

// If returns thenVal when cond is true, otherwise elseVal.
// Transpiles to CEL: (cond ? thenVal : elseVal).
func If[T any](cond bool, thenVal, elseVal T) T {
	if cond {
		return thenVal
	}
	return elseVal
}

// Range returns [0, 1, ..., n-1] for building constant index tables in Go.
func Range(n int) []int {
	out := make([]int, n)
	for i := 0; i < n; i++ {
		out[i] = i
	}
	return out
}

// User models Narratron's runtime `user` variable for typed Go game functions.
type User struct {
	Username string `json:"username"`
}

// CanvasPoint models a 2D point in Narratron's canvas coordinate system (0..10000).
type CanvasPoint struct {
	X int `json:"x"`
	Y int `json:"y"`
}

// CanvasBounds models a bounding box on the Narratron canvas.
type CanvasBounds struct {
	X      int `json:"x"`
	Y      int `json:"y"`
	Width  int `json:"width"`
	Height int `json:"height"`
}

// CanvasPage models the active page in Narratron's canvas snapshot.
type CanvasPage struct {
	ID        string `json:"id"`
	SceneID   string `json:"scene_id"`
	AssetID   string `json:"asset_id"`
	MediaKind string `json:"media_kind"`
	Width     int    `json:"width"`
	Height    int    `json:"height"`
}

// CanvasEvent models an incoming canvas interaction event.
type CanvasEvent struct {
	ID             string       `json:"id"`
	Kind           string       `json:"kind"`
	Actor          string       `json:"actor"`
	PageID         string       `json:"page_id"`
	CanvasRevision int          `json:"canvas_revision"`
	ObjectIDs      []string     `json:"object_ids"`
	Point          *CanvasPoint `json:"point"`
	RegionIDs      []string     `json:"region_ids"`
	Key            string       `json:"key"`
	BindingID      string       `json:"binding_id"`
}

// Canvas models Narratron's runtime `canvas` observation snapshot.
type Canvas struct {
	Version  int          `json:"version"`
	Revision int          `json:"revision"`
	Page     *CanvasPage  `json:"page"`
	Tray     []string     `json:"tray"`
	Event    *CanvasEvent `json:"event"`
}

// PageTarget addresses an existing canvas page by ID.
type PageTarget struct {
	PageID string `json:"page_id"`
}

// PutStampEffect models a `put_stamp` canvas effect command.
type PutStampEffect struct {
	Op        string      `json:"op"`
	Target    PageTarget  `json:"target"`
	Key       string      `json:"key"`
	AssetID   string      `json:"asset_id"`
	Center    CanvasPoint `json:"center"`
	Width     int         `json:"width"`
	Rotation  int         `json:"rotation"`
	Draggable bool        `json:"draggable"`
}

// RemoveStampEffect models a `remove_stamp` canvas effect command.
type RemoveStampEffect struct {
	Op     string     `json:"op"`
	Target PageTarget `json:"target"`
	Key    string     `json:"key"`
}

#pragma once
#include <expected>
#include <system_error>

namespace ii::virtualizer::detail {

// Reports whether the supplied descriptors supported a complete direct copy.
// Unavailable leaves the private destination empty for the caller's fallback.
enum class DirectSparseCopyOutcome { copied, unavailable };

// Copy a regular source into an empty, distinct, caller-owned regular file.
// Both descriptors remain owned by the caller. The source cursor and both
// descriptor status flags are restored before return. Successful copies keep
// logical size and holes; unsupported direct I/O returns unavailable after
// discarding partial destination bytes. Other failures return an error and
// the caller must discard the private destination. No concurrent mutation of
// either descriptor or file is permitted during the call.
[[nodiscard]] std::expected<DirectSparseCopyOutcome,std::error_code>
tryDirectSparseCopy(int source,int destination);

// The paced variant enforces a minimum interval per copied data chunk when
// rateMiBPerSecond is nonzero. Holes require no I/O and are not paced. The
// caller retains ownership and must discard a destination on any hard error.
[[nodiscard]] std::expected<DirectSparseCopyOutcome,std::error_code>
tryDirectSparseCopy(int source,int destination,unsigned rateMiBPerSecond);

} // namespace ii::virtualizer::detail

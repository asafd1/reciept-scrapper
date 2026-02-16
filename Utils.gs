/**
 * Shared Utility Functions
 * General-purpose helpers used across multiple modules
 */

/**
 * Truncates a string to a maximum length while preserving file extension
 * @param {string} str - The string to truncate
 * @param {number} maxLength - Maximum length including extension
 * @param {string} extension - File extension to preserve (e.g., ".pdf")
 * @return {string} Truncated string with extension preserved
 */
function truncateWithExtension(str, maxLength, extension) {
  if (!str || str.length <= maxLength) {
    return str;
  }

  // Reserve space for extension
  const extLength = extension ? extension.length : 0;
  const availableLength = maxLength - extLength;

  if (availableLength <= 0) {
    return extension || '';
  }

  // Truncate and add extension
  const truncated = str.substring(0, availableLength);
  return extension ? truncated + extension : truncated;
}

/**
 * Sanitizes a string for use in filenames
 * Removes or replaces invalid characters
 * @param {string} str - The string to sanitize
 * @param {RegExp} pattern - Pattern of characters to remove (from CONFIG)
 * @param {string} replacement - Replacement character (default: empty string)
 * @return {string} Sanitized string safe for filenames
 */
function sanitizeString(str, pattern, replacement = '') {
  if (!str) return '';

  return str
    .replace(pattern, replacement)
    .trim()
    .replace(/\s+/g, ' '); // Normalize whitespace
}

/**
 * Extracts file extension from filename or content type
 * @param {string} filename - Filename or content type
 * @return {string} File extension with dot (e.g., ".pdf") or empty string
 */
function getExtension(filename) {
  if (!filename) return '';

  const lastDot = filename.lastIndexOf('.');
  if (lastDot === -1) return '';

  return filename.substring(lastDot).toLowerCase();
}

/**
 * Formats a date object to a readable string
 * @param {Date} date - Date to format
 * @param {string} format - Format pattern ('YYYY-MM-DD', 'MM/DD/YYYY', etc.)
 * @return {string} Formatted date string
 */
function formatDate(date, format = 'YYYY-MM-DD') {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');

  return format
    .replace('YYYY', year)
    .replace('MM', month)
    .replace('DD', day);
}

/**
 * Safely logs a message with a prefix
 * Handles null/undefined values gracefully
 * @param {string} prefix - Log prefix (e.g., "[EmailProcessor]")
 * @param {*} message - Message to log
 */
function safeLog(prefix, message) {
  try {
    const messageStr = message != null ? String(message) : 'null';
    Logger.log(`${prefix} ${messageStr}`);
  } catch (error) {
    Logger.log(`${prefix} [Error logging message: ${error.message}]`);
  }
}

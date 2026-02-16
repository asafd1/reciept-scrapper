/**
 * Date Utility Functions for Time-Based Email Filtering
 * Handles date calculations and formatting for Gmail query construction
 */

/**
 * Formats a Date object to Gmail query format (YYYY/MM/DD)
 * @param {Date} date - The date to format
 * @return {string} Formatted date string (e.g., "2026/02/16")
 */
function formatDateForGmail(date) {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${year}/${month}/${day}`;
}

/**
 * Calculates date N days ago from today
 * Sets time to start of day (00:00:00) to avoid time-of-day issues
 * @param {number} daysBack - Number of days to go back
 * @return {Date} Date object for N days ago
 */
function getDateDaysAgo(daysBack) {
  const date = new Date();
  date.setDate(date.getDate() - daysBack);
  // Set to start of day to avoid time-of-day issues
  date.setHours(0, 0, 0, 0);
  return date;
}

/**
 * Parses date string in YYYY/MM/DD format
 * @param {string} dateString - Date in YYYY/MM/DD format
 * @return {Date} Parsed date object
 * @throws {Error} If date format is invalid
 */
function parseGmailDateString(dateString) {
  if (!dateString) return null;

  const parts = dateString.split('/');
  if (parts.length !== 3) {
    throw new Error(`Invalid date format: ${dateString}. Expected YYYY/MM/DD`);
  }

  const year = parseInt(parts[0], 10);
  const month = parseInt(parts[1], 10) - 1; // JS months are 0-indexed
  const day = parseInt(parts[2], 10);

  const date = new Date(year, month, day);
  if (isNaN(date.getTime())) {
    throw new Error(`Invalid date values: ${dateString}`);
  }

  return date;
}

/**
 * Builds date range query parts for Gmail search
 * Returns array of Gmail query parts like ['after:2026/01/17'] or ['after:2025/01/01', 'before:2025/12/31']
 *
 * @param {Object} timeRangeConfig - Time range configuration object
 * @param {boolean} timeRangeConfig.enabled - Whether time filtering is enabled
 * @param {number} timeRangeConfig.daysBack - Number of days to look back
 * @param {string} timeRangeConfig.startDate - Optional start date (YYYY/MM/DD)
 * @param {string} timeRangeConfig.endDate - Optional end date (YYYY/MM/DD)
 * @return {Array<string>} Array of Gmail query parts (empty array if disabled)
 */
function buildDateRangeQuery(timeRangeConfig) {
  if (!timeRangeConfig || !timeRangeConfig.enabled) {
    return [];
  }

  const queryParts = [];

  try {
    // Handle explicit start date or calculate from daysBack
    if (timeRangeConfig.startDate) {
      // Validate and use explicit start date
      parseGmailDateString(timeRangeConfig.startDate); // Validate format
      queryParts.push(`after:${timeRangeConfig.startDate}`);
    } else if (timeRangeConfig.daysBack != null && timeRangeConfig.daysBack >= 0) {
      // Calculate relative start date
      const startDate = getDateDaysAgo(timeRangeConfig.daysBack);
      queryParts.push(`after:${formatDateForGmail(startDate)}`);
    }

    // Handle explicit end date (less common, useful for historical processing)
    if (timeRangeConfig.endDate) {
      // Validate and use explicit end date
      parseGmailDateString(timeRangeConfig.endDate); // Validate format
      queryParts.push(`before:${timeRangeConfig.endDate}`);
    }
  } catch (error) {
    Logger.log(`[DateUtils] Error building date range query: ${error.message}`);
    throw error; // Re-throw so caller can handle
  }

  return queryParts;
}

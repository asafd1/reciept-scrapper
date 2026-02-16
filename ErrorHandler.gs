/**
 * Error Handling and Notification System
 * Tracks errors during batch processing and sends summary notifications
 */

/**
 * Creates an error tracker object for batch processing
 * @return {Object} Error tracker with counters and error details
 */
function createErrorTracker() {
  return {
    totalProcessed: 0,
    successful: 0,
    failed: 0,
    skipped: 0,
    consecutiveErrors: 0,
    errors: [] // Array of error detail objects
  };
}

/**
 * Records a successful operation
 * @param {Object} tracker - Error tracker object
 */
function recordSuccess(tracker) {
  tracker.totalProcessed++;
  tracker.successful++;
  tracker.consecutiveErrors = 0; // Reset consecutive error counter
}

/**
 * Records a failed operation
 * @param {Object} tracker - Error tracker object
 * @param {string} context - Context description (e.g., email subject)
 * @param {Error} error - The error object
 */
function recordFailure(tracker, context, error) {
  tracker.totalProcessed++;
  tracker.failed++;
  tracker.consecutiveErrors++;

  tracker.errors.push({
    context: context,
    message: error.message,
    stack: error.stack || 'No stack trace',
    timestamp: new Date()
  });
}

/**
 * Records a skipped operation
 * @param {Object} tracker - Error tracker object
 * @param {string} reason - Reason for skipping
 */
function recordSkipped(tracker, reason) {
  tracker.totalProcessed++;
  tracker.skipped++;
  tracker.consecutiveErrors = 0; // Skips don't count as errors
}

/**
 * Checks if circuit breaker should trigger (too many consecutive errors)
 * @param {Object} tracker - Error tracker object
 * @return {boolean} True if should stop processing
 */
function shouldStopProcessing(tracker) {
  const maxErrors = CONFIG.errors.maxConsecutiveErrors;
  if (tracker.consecutiveErrors >= maxErrors) {
    Logger.log(`[ErrorHandler] Circuit breaker triggered: ${tracker.consecutiveErrors} consecutive errors`);
    return true;
  }
  return false;
}

/**
 * Sends error notification email with summary
 * @param {Object} tracker - Error tracker object
 * @param {Error} criticalError - Optional critical error that stopped processing
 */
function sendErrorNotification(tracker, criticalError = null) {
  try {
    if (!CONFIG.errors.sendNotifications) {
      return;
    }

    const recipientEmail = CONFIG.errors.notificationEmail;
    if (!recipientEmail || recipientEmail === 'USER_EMAIL_HERE') {
      Logger.log('[ErrorHandler] Notification email not configured');
      return;
    }

    // Build email subject
    const subject = criticalError
      ? 'Receipt Scraper: Critical Error'
      : `Receipt Scraper: Processing Complete (${tracker.failed} errors)`;

    // Build email body
    let body = '=== Receipt Scraper Processing Summary ===\n\n';

    if (criticalError) {
      body += `CRITICAL ERROR:\n${criticalError.message}\n\n`;
      body += `Stack Trace:\n${criticalError.stack || 'No stack trace'}\n\n`;
      body += '---\n\n';
    }

    body += `Summary:\n`;
    body += `- Total Processed: ${tracker.totalProcessed}\n`;
    body += `- Successful: ${tracker.successful}\n`;
    body += `- Failed: ${tracker.failed}\n`;
    body += `- Skipped: ${tracker.skipped}\n`;
    body += `- Consecutive Errors: ${tracker.consecutiveErrors}\n\n`;

    if (tracker.errors.length > 0) {
      body += `Error Details (${tracker.errors.length}):\n`;
      body += '---\n\n';

      tracker.errors.forEach((err, index) => {
        body += `${index + 1}. ${err.context}\n`;
        body += `   Error: ${err.message}\n`;
        body += `   Time: ${err.timestamp.toLocaleString()}\n`;
        if (err.stack) {
          body += `   Stack: ${err.stack.substring(0, 200)}...\n`;
        }
        body += '\n';
      });
    }

    body += '\n---\n';
    body += `Time: ${new Date().toLocaleString()}\n`;
    body += 'Receipt Scraper - Google Apps Script';

    // Send email
    MailApp.sendEmail({
      to: recipientEmail,
      subject: subject,
      body: body
    });

    Logger.log(`[ErrorHandler] Notification sent to: ${recipientEmail}`);

  } catch (error) {
    Logger.log(`[ErrorHandler] Failed to send notification: ${error.message}`);
  }
}

/**
 * Logs error details to console
 * @param {string} context - Context description
 * @param {Error} error - The error object
 */
function logError(context, error) {
  Logger.log(`[ERROR] ${context}`);
  Logger.log(`  Message: ${error.message}`);
  if (error.stack) {
    Logger.log(`  Stack: ${error.stack}`);
  }
}

/**
 * Generates a summary log message from tracker
 * @param {Object} tracker - Error tracker object
 * @return {string} Summary message
 */
function getSummaryMessage(tracker) {
  return `Processing complete: ${tracker.successful} successful, ${tracker.failed} failed, ${tracker.skipped} skipped`;
}

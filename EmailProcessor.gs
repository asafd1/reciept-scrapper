/**
 * Email Processing Module
 * Handles Gmail query construction, email retrieval, and processing labels
 * ENHANCED with time range filtering support
 */

/**
 * Builds Gmail search query from configuration
 * Combines labels, senders, keywords, and time range filters
 * @return {string} Gmail query string
 */
function buildGmailQuery() {
  const config = CONFIG.email;
  const queryParts = [];

  // Label filters (OR logic)
  if (config.labels && config.labels.length > 0) {
    const labelQuery = config.labels.map(label => `label:${label}`).join(' OR ');
    queryParts.push(`(${labelQuery})`);
  }

  // Sender filters (OR logic)
  if (config.senders && config.senders.length > 0) {
    const senderQuery = config.senders.map(sender => `from:${sender}`).join(' OR ');
    queryParts.push(`(${senderQuery})`);
  }

  // Subject keyword filters (OR logic)
  if (config.subjectKeywords && config.subjectKeywords.length > 0) {
    const subjectQuery = config.subjectKeywords.map(kw => `subject:"${kw}"`).join(' OR ');
    queryParts.push(`(${subjectQuery})`);
  }

  // NEW: Time range filters
  try {
    const dateRangeParts = buildDateRangeQuery(config.timeRange);
    if (dateRangeParts.length > 0) {
      queryParts.push(...dateRangeParts);
      Logger.log(`[EmailProcessor] Time range filters added: ${dateRangeParts.join(', ')}`);
    }
  } catch (error) {
    Logger.log(`[EmailProcessor] Error adding time range filters: ${error.message}`);
    // Continue without time filtering if there's an error
  }

  // Exclude already processed emails
  if (config.markAsProcessed && config.processedLabel) {
    queryParts.push(`-label:${config.processedLabel}`);
  }

  // Filter for emails with attachments
  // Skip this filter if custom extraction is enabled (allows emails without attachments)
  const customExtractionEnabled = CONFIG.customExtraction && CONFIG.customExtraction.enabled;
  if (!customExtractionEnabled) {
    queryParts.push('has:attachment');
    Logger.log('[EmailProcessor] Filtering for emails with attachments only');
  } else {
    Logger.log('[EmailProcessor] Custom extraction enabled - including emails without attachments');
  }

  const finalQuery = queryParts.join(' ');
  return finalQuery;
}

/**
 * Retrieves receipt emails from Gmail based on configured filters
 * @return {Array<GmailThread>} Array of Gmail thread objects
 */
function getReceiptEmails() {
  try {
    // Ensure config has timeRange for backwards compatibility
    if (!CONFIG.email.timeRange) {
      CONFIG.email.timeRange = { enabled: false };
      Logger.log('[EmailProcessor] timeRange config missing, defaulting to disabled');
    }

    const query = buildGmailQuery();
    Logger.log('[EmailProcessor] Gmail Query: ' + query);

    // Execute search with results limit
    const maxThreads = CONFIG.email.maxThreadsPerRun || 50;
    const threads = GmailApp.search(query, 0, maxThreads);

    Logger.log(`[EmailProcessor] Found ${threads.length} email threads`);
    return threads;

  } catch (error) {
    Logger.log(`[EmailProcessor] Error retrieving emails: ${error.message}`);
    throw error;
  }
}

/**
 * Marks an email thread as processed by adding a label
 * @param {GmailThread} thread - The Gmail thread to mark
 */
function markAsProcessed(thread) {
  try {
    if (!CONFIG.email.markAsProcessed) {
      return; // Feature disabled
    }

    const labelName = CONFIG.email.processedLabel;
    if (!labelName) {
      Logger.log('[EmailProcessor] Processed label name not configured');
      return;
    }

    // Get or create label
    let label = GmailApp.getUserLabelByName(labelName);
    if (!label) {
      Logger.log(`[EmailProcessor] Creating label: ${labelName}`);
      label = GmailApp.createLabel(labelName);
    }

    // Add label to thread
    thread.addLabel(label);
    Logger.log(`[EmailProcessor] Thread marked as processed`);

  } catch (error) {
    Logger.log(`[EmailProcessor] Error marking as processed: ${error.message}`);
    // Non-critical error, don't throw
  }
}

/**
 * Gets all messages from a thread
 * @param {GmailThread} thread - The Gmail thread
 * @return {Array<GmailMessage>} Array of messages in the thread
 */
function getMessagesFromThread(thread) {
  try {
    return thread.getMessages();
  } catch (error) {
    Logger.log(`[EmailProcessor] Error getting messages from thread: ${error.message}`);
    return [];
  }
}

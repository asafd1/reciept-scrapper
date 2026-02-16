/**
 * Main Orchestration Module
 * Entry points, workflow coordination, trigger management, and test functions
 */

// ============================================================================
// MAIN WORKFLOW
// ============================================================================

/**
 * Main entry point: Processes receipt emails and saves attachments to Drive
 * Called manually or via time-based trigger
 */
function processReceipts() {
  const tracker = createErrorTracker();
  let criticalError = null;

  try {
    Logger.log('=== Receipt Scraper Starting ===');
    Logger.log(`Time: ${new Date().toLocaleString()}`);

    // Validate configuration
    if (!validateDriveFolder()) {
      throw new Error('Drive folder validation failed. Check CONFIG.drive.baseFolderId');
    }

    // Get receipt emails (filtered by time range and other criteria)
    const threads = getReceiptEmails();
    Logger.log(`Processing ${threads.length} email thread(s)`);

    if (threads.length === 0) {
      Logger.log('No emails found matching criteria');
      Logger.log('=== Receipt Scraper Complete ===');
      return;
    }

    // Process each thread
    for (let i = 0; i < threads.length; i++) {
      const thread = threads[i];
      const messages = getMessagesFromThread(thread);

      Logger.log(`\n--- Thread ${i + 1}/${threads.length} ---`);

      try {
        let threadProcessed = false;

        // Process each message in thread
        for (let j = 0; j < messages.length; j++) {
          const message = messages[j];
          const subject = message.getSubject();
          const sender = message.getFrom();

          Logger.log(`Message: "${subject}" from ${sender}`);

          try {
            // Extract attachments
            let attachments = extractAttachments(message);

            // If no attachments found, try custom extraction
            if (attachments.length === 0) {
              Logger.log('No valid attachments found, attempting custom extraction...');
              attachments = extractFromEmailBody(message);

              if (attachments.length === 0) {
                Logger.log('No attachments or custom extraction results found, skipping');
                recordSkipped(tracker, 'No valid attachments or custom extraction');
                continue;
              }

              Logger.log(`Custom extraction successful: ${attachments.length} file(s) extracted`);
            }

            // Process each attachment
            for (let k = 0; k < attachments.length; k++) {
              const attachmentData = attachments[k];

              try {
                // Generate filename
                const filename = generateFileName(message, attachmentData.blob);
                Logger.log(`Generated filename: ${filename}`);

                // Get year folder
                const emailDate = message.getDate();
                const year = emailDate.getFullYear();
                const folder = getOrCreateYearFolder(year);

                // Check duplicates and handle according to strategy
                const finalFilename = CONFIG.processing.duplicateCheck
                  ? handleDuplicateFilename(folder, filename)
                  : filename;

                if (!finalFilename) {
                  Logger.log(`Skipping duplicate: ${filename}`);
                  recordSkipped(tracker, 'Duplicate file');
                  continue;
                }

                // Save file to Drive
                saveFile(folder, attachmentData.blob, finalFilename);
                recordSuccess(tracker);
                threadProcessed = true;

              } catch (attachmentError) {
                logError(`Processing attachment ${attachmentData.name}`, attachmentError);
                recordFailure(tracker, `Attachment: ${attachmentData.name}`, attachmentError);

                if (shouldStopProcessing(tracker)) {
                  throw new Error('Too many consecutive errors, stopping');
                }
              }
            }

          } catch (messageError) {
            logError(`Processing message: ${subject}`, messageError);
            recordFailure(tracker, `Message: ${subject}`, messageError);

            if (!CONFIG.errors.skipFailedEmails) {
              throw messageError; // Re-throw if not configured to skip
            }

            if (shouldStopProcessing(tracker)) {
              throw new Error('Too many consecutive errors, stopping');
            }
          }
        }

        // Mark thread as processed if we successfully processed any message
        if (threadProcessed) {
          markAsProcessed(thread);
        }

      } catch (threadError) {
        logError(`Processing thread ${i + 1}`, threadError);
        recordFailure(tracker, `Thread ${i + 1}`, threadError);

        if (!CONFIG.errors.skipFailedEmails) {
          throw threadError;
        }

        if (shouldStopProcessing(tracker)) {
          throw new Error('Too many consecutive errors, stopping');
        }
      }
    }

  } catch (error) {
    criticalError = error;
    logError('Critical error in processReceipts', error);
  } finally {
    // Log summary
    Logger.log('\n=== Processing Summary ===');
    Logger.log(getSummaryMessage(tracker));

    // Send notification if there were errors or critical failure
    if (tracker.failed > 0 || criticalError) {
      sendErrorNotification(tracker, criticalError);
    }

    Logger.log('=== Receipt Scraper Complete ===');
  }
}

// ============================================================================
// TRIGGER MANAGEMENT
// ============================================================================

/**
 * Sets up daily time-based trigger for automatic processing
 * Run this once to install the trigger
 */
function setupTriggers() {
  // Remove existing triggers first (avoid duplicates)
  removeTriggers();

  // Create daily trigger at 2 AM
  ScriptApp.newTrigger('processReceipts')
    .timeBased()
    .atHour(2)
    .everyDays(1)
    .create();

  Logger.log('Daily trigger installed: processReceipts will run at 2 AM every day');
}

/**
 * Removes all project triggers
 * Run this to stop automatic processing
 */
function removeTriggers() {
  const triggers = ScriptApp.getProjectTriggers();
  for (let i = 0; i < triggers.length; i++) {
    ScriptApp.deleteTrigger(triggers[i]);
  }
  Logger.log(`Removed ${triggers.length} trigger(s)`);
}

// ============================================================================
// TEST FUNCTIONS
// ============================================================================

/**
 * Test: Validates configuration and Drive folder access
 */
function testConfig() {
  Logger.log('=== Testing Configuration ===');

  // Log CONFIG
  Logger.log('\n--- CONFIG ---');
  Logger.log(`Drive Base Folder ID: ${CONFIG.drive.baseFolderId}`);
  Logger.log(`Create Year Folders: ${CONFIG.drive.createYearFolders}`);
  Logger.log(`Allowed Types: ${CONFIG.drive.allowedFileTypes.join(', ')}`);
  Logger.log(`\nEmail Labels: ${CONFIG.email.labels.join(', ')}`);
  Logger.log(`Email Senders: ${CONFIG.email.senders.join(', ')}`);
  Logger.log(`Subject Keywords: ${CONFIG.email.subjectKeywords.join(', ')}`);
  Logger.log(`Max Threads Per Run: ${CONFIG.email.maxThreadsPerRun}`);

  // Log time range config
  Logger.log(`\n--- Time Range Configuration ---`);
  Logger.log(`Enabled: ${CONFIG.email.timeRange.enabled}`);
  Logger.log(`Days Back: ${CONFIG.email.timeRange.daysBack}`);
  Logger.log(`Start Date: ${CONFIG.email.timeRange.startDate || 'null'}`);
  Logger.log(`End Date: ${CONFIG.email.timeRange.endDate || 'null'}`);

  // Test Drive folder access
  Logger.log('\n--- Testing Drive Access ---');
  const isValid = validateDriveFolder();
  Logger.log(`Drive folder valid: ${isValid}`);

  if (isValid) {
    // Try to get/create current year folder
    const currentYear = new Date().getFullYear();
    try {
      const folder = getOrCreateYearFolder(currentYear);
      Logger.log(`Year folder accessible: ${folder.getName()}`);
    } catch (error) {
      Logger.log(`Error accessing year folder: ${error.message}`);
    }
  }

  Logger.log('\n=== Configuration Test Complete ===');
}

/**
 * Test: Displays Gmail query and finds matching emails
 */
function testEmailQuery() {
  Logger.log('=== Testing Email Query ===');

  try {
    const query = buildGmailQuery();
    Logger.log(`\nGenerated Query:\n${query}`);

    Logger.log('\n--- Searching Gmail ---');
    const threads = GmailApp.search(query, 0, 5); // Get first 5 for testing
    Logger.log(`Found ${threads.length} thread(s)`);

    if (threads.length > 0) {
      Logger.log('\n--- Sample Results ---');
      for (let i = 0; i < Math.min(threads.length, 3); i++) {
        const messages = threads[i].getMessages();
        const firstMessage = messages[0];
        Logger.log(`\n${i + 1}. ${firstMessage.getSubject()}`);
        Logger.log(`   From: ${firstMessage.getFrom()}`);
        Logger.log(`   Date: ${firstMessage.getDate()}`);
        Logger.log(`   Attachments: ${firstMessage.getAttachments().length}`);
      }
    }

  } catch (error) {
    Logger.log(`Error: ${error.message}`);
  }

  Logger.log('\n=== Email Query Test Complete ===');
}

/**
 * Test: Tests date utilities and time range query building
 */
function testDateUtils() {
  Logger.log('=== Testing Date Utilities ===');

  // Test date formatting
  const testDate = new Date(2026, 1, 16); // Feb 16, 2026
  const formatted = formatDateForGmail(testDate);
  Logger.log(`Date formatting (Feb 16, 2026): ${formatted}`);

  // Test days ago calculation
  const thirtyDaysAgo = getDateDaysAgo(30);
  Logger.log(`30 days ago: ${formatDateForGmail(thirtyDaysAgo)}`);

  const sevenDaysAgo = getDateDaysAgo(7);
  Logger.log(`7 days ago: ${formatDateForGmail(sevenDaysAgo)}`);

  // Test query building
  Logger.log('\n--- Query Building Tests ---');

  const config1 = { enabled: true, daysBack: 30 };
  const query1 = buildDateRangeQuery(config1);
  Logger.log(`daysBack: 30 → ${query1.join(', ')}`);

  const config2 = { enabled: true, daysBack: 7 };
  const query2 = buildDateRangeQuery(config2);
  Logger.log(`daysBack: 7 → ${query2.join(', ')}`);

  const config3 = { enabled: true, startDate: '2025/01/01', endDate: '2025/12/31' };
  const query3 = buildDateRangeQuery(config3);
  Logger.log(`Specific range (2025) → ${query3.join(', ')}`);

  const config4 = { enabled: false, daysBack: 30 };
  const query4 = buildDateRangeQuery(config4);
  Logger.log(`Disabled → ${query4.length === 0 ? 'empty (correct)' : 'ERROR'}`);

  Logger.log('\n=== Date Utils Test Complete ===');
}

/**
 * Test: Tests time range query integration with email search
 */
function testTimeRangeQuery() {
  Logger.log('=== Testing Time Range Query Integration ===');

  try {
    // Save original config
    const originalEnabled = CONFIG.email.timeRange.enabled;
    const originalDaysBack = CONFIG.email.timeRange.daysBack;
    const maxThreads = CONFIG.email.maxThreadsPerRun || 50;

    // Test with different time ranges
    Logger.log('\n--- Test 1: Last 7 days ---');
    CONFIG.email.timeRange.enabled = true;
    CONFIG.email.timeRange.daysBack = 7;
    let query = buildGmailQuery();
    Logger.log(`Query: ${query}`);
    let threads = GmailApp.search(query, 0, maxThreads);
    let messageCount = countMessagesInThreads(threads);
    Logger.log(`Results: ${threads.length} thread(s), ${messageCount} email(s)`);

    Logger.log('\n--- Test 2: Last 30 days ---');
    CONFIG.email.timeRange.daysBack = 30;
    query = buildGmailQuery();
    Logger.log(`Query: ${query}`);
    threads = GmailApp.search(query, 0, maxThreads);
    messageCount = countMessagesInThreads(threads);
    Logger.log(`Results: ${threads.length} thread(s), ${messageCount} email(s)`);

    Logger.log('\n--- Test 3: Time range disabled ---');
    CONFIG.email.timeRange.enabled = false;
    query = buildGmailQuery();
    Logger.log(`Query: ${query}`);
    threads = GmailApp.search(query, 0, maxThreads);
    messageCount = countMessagesInThreads(threads);
    Logger.log(`Results: ${threads.length} thread(s), ${messageCount} email(s)`);

    // Restore original config
    CONFIG.email.timeRange.enabled = originalEnabled;
    CONFIG.email.timeRange.daysBack = originalDaysBack;

  } catch (error) {
    Logger.log(`Error: ${error.message}`);
  }

  Logger.log('\n=== Time Range Query Test Complete ===');
}

/**
 * Helper: Counts total messages across multiple threads
 * @param {Array<GmailThread>} threads - Array of Gmail threads
 * @return {number} Total message count
 */
function countMessagesInThreads(threads) {
  let total = 0;
  for (let i = 0; i < threads.length; i++) {
    const messages = threads[i].getMessages();
    total += messages.length;
  }
  return total;
}

/**
 * Test: Tests filename generation with sample data
 */
function testFileNaming() {
  Logger.log('=== Testing File Naming ===');

  // Note: This test requires an actual email to work properly
  // Run testEmailQuery first to ensure you have test emails

  try {
    const threads = getReceiptEmails();
    if (threads.length === 0) {
      Logger.log('No emails found. Create test emails first.');
      return;
    }

    const messages = threads[0].getMessages();
    const message = messages[0];
    const attachments = message.getAttachments();

    if (attachments.length === 0) {
      Logger.log('No attachments found in first email.');
      return;
    }

    const filename = generateFileName(message, attachments[0]);
    Logger.log(`\nGenerated filename: ${filename}`);
    Logger.log(`Email subject: ${message.getSubject()}`);
    Logger.log(`Email sender: ${message.getFrom()}`);
    Logger.log(`Email date: ${message.getDate()}`);

  } catch (error) {
    Logger.log(`Error: ${error.message}`);
  }

  Logger.log('\n=== File Naming Test Complete ===');
}

/**
 * Test: Tests Drive operations (folder creation, duplicate detection)
 */
function testDriveOperations() {
  Logger.log('=== Testing Drive Operations ===');

  try {
    const currentYear = new Date().getFullYear();

    // Test folder creation
    Logger.log(`\nTesting year folder for ${currentYear}...`);
    const folder = getOrCreateYearFolder(currentYear);
    Logger.log(`Folder: ${folder.getName()}`);
    Logger.log(`Folder ID: ${folder.getId()}`);

    // Test duplicate checking
    Logger.log('\n--- Testing Duplicate Detection ---');
    const testFilename = 'test-receipt.pdf';
    const exists = checkDuplicateExists(folder, testFilename);
    Logger.log(`File "${testFilename}" exists: ${exists}`);

  } catch (error) {
    Logger.log(`Error: ${error.message}`);
  }

  Logger.log('\n=== Drive Operations Test Complete ===');
}

/**
 * Test: Tests error handling and notification
 */
function testErrorHandling() {
  Logger.log('=== Testing Error Handling ===');

  const tracker = createErrorTracker();

  // Simulate some operations
  recordSuccess(tracker);
  recordSuccess(tracker);
  recordFailure(tracker, 'Test email 1', new Error('Simulated error'));
  recordSkipped(tracker, 'Duplicate file');
  recordFailure(tracker, 'Test email 2', new Error('Another error'));

  Logger.log('\n--- Tracker Summary ---');
  Logger.log(getSummaryMessage(tracker));
  Logger.log(`Consecutive errors: ${tracker.consecutiveErrors}`);

  // Test notification
  Logger.log('\n--- Sending Test Notification ---');
  sendErrorNotification(tracker, null);

  Logger.log('\n=== Error Handling Test Complete ===');
}

/**
 * Test: Tests custom extraction functionality
 * Requires an email from a configured sender (e.g., mei-avivim)
 */
function testCustomExtraction() {
  Logger.log('=== Testing Custom Extraction ===');

  try {
    // Check if custom extraction is enabled
    if (!CONFIG.customExtraction || !CONFIG.customExtraction.enabled) {
      Logger.log('Custom extraction is disabled in CONFIG');
      Logger.log('Enable it in Config.gs to test');
      return;
    }

    Logger.log('\n--- Custom Extraction Configuration ---');
    Logger.log(`Enabled: ${CONFIG.customExtraction.enabled}`);
    Logger.log(`Number of rules: ${CONFIG.customExtraction.rules.length}`);

    for (let i = 0; i < CONFIG.customExtraction.rules.length; i++) {
      const rule = CONFIG.customExtraction.rules[i];
      Logger.log(`\nRule ${i + 1}:`);
      Logger.log(`  Name: ${rule.name}`);
      Logger.log(`  Sender: ${rule.sender}`);
      Logger.log(`  Method: ${rule.method}`);
      Logger.log(`  URL Pattern: ${rule.urlPattern}`);
      Logger.log(`  API Endpoint: ${rule.apiEndpoint}`);
    }

    // Search for emails from configured senders
    Logger.log('\n--- Searching for test emails ---');
    const rule = CONFIG.customExtraction.rules[0]; // Test with first rule
    const searchQuery = `from:${rule.sender}`;
    Logger.log(`Search query: ${searchQuery}`);

    const threads = GmailApp.search(searchQuery, 0, 5);
    Logger.log(`Found ${threads.length} thread(s)`);

    if (threads.length === 0) {
      Logger.log('\nNo test emails found.');
      Logger.log('To test, send an email from a configured sender with a URL in the body');
      return;
    }

    // Test with first message
    const messages = threads[0].getMessages();
    const message = messages[0];

    Logger.log('\n--- Test Email Details ---');
    Logger.log(`Subject: ${message.getSubject()}`);
    Logger.log(`From: ${message.getFrom()}`);
    Logger.log(`Date: ${message.getDate()}`);

    // Test extraction
    Logger.log('\n--- Attempting Custom Extraction ---');
    const attachments = extractFromEmailBody(message);

    if (attachments.length === 0) {
      Logger.log('No files extracted. Check:');
      Logger.log('1. Email body contains the expected URL pattern');
      Logger.log('2. API endpoint is accessible');
      Logger.log('3. Regex pattern matches the URL in the email');
    } else {
      Logger.log(`\nSuccessfully extracted ${attachments.length} file(s):`);
      for (let i = 0; i < attachments.length; i++) {
        const att = attachments[i];
        Logger.log(`  ${i + 1}. ${att.name} (${att.size} bytes, ${att.type})`);
      }

      // Optionally save to Drive for verification
      Logger.log('\n--- Saving to Drive ---');
      const year = message.getDate().getFullYear();
      const folder = getOrCreateYearFolder(year);

      for (let i = 0; i < attachments.length; i++) {
        const att = attachments[i];
        const filename = `TEST-${att.name}`;
        saveFile(folder, att.blob, filename);
        Logger.log(`Saved: ${filename}`);
      }
    }

  } catch (error) {
    Logger.log(`\nError: ${error.message}`);
    Logger.log(error.stack);
  }

  Logger.log('\n=== Custom Extraction Test Complete ===');
}


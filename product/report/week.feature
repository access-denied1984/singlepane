Feature: The week's report
  The report counts what the journals hold for a week: the merges and the owner's answers.

  Rule: The report lists the week's merges

    Scenario: A task merged this week is listed
      Given task 1 is merged after the owner's yes
      When the owner opens the report of this week
      Then the report lists task 1 as merged

    Scenario: A task merged this week is not listed in another week
      Given task 1 is merged after the owner's yes
      When the owner opens the report of the week before
      Then the report lists no merges

  Rule: The report counts the owner's answers

    Scenario: The owner's yes is counted
      Given task 1 is merged after the owner's yes
      When the owner opens the report of this week
      Then the report counts 1 owner answer
